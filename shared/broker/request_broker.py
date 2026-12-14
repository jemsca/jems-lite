"""Validate and dispatch one hub-mediated tool request over JSON stdio."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from shared.broker import audit_capture, hub_worker, permission_gate, request_cache, request_registry, secret_scope, stream_protocol
from shared.data.file_lock import FileLock

JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
ACTIVE_CLIENT_ENV = "JEMS_ACTIVE_CLIENT"
TARGET_TIMEOUT_SECONDS = 180
MAILBOX_SWEEP_TIMEOUT_SECONDS = 300
# After a streaming caller stops, the target gets this long to notice its
# closed stdout and finish (an #ai handler logs its usage) before it is killed.
STREAM_STOP_GRACE_SECONDS = 2.0

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_SENSITIVE_ENV_RE = re.compile(
    r"(?:token|secret|password|credential|session|auth|api[_-]?key|"
    r"(?:folder|calendar)[_-]?id)",
    re.I,
)
_REQUEST_ID_MAX_LENGTH = 128
_IDEMPOTENCY_KEY_MAX_LENGTH = 256
_REQUIRED_ENVELOPE_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_ENVELOPE_KEYS = {"idempotency_key", "route"} | audit_capture.ENVELOPE_KEYS


def _response(request_id: Optional[str], status: str, result: object = None, error: Optional[dict] = None) -> dict:
    response = {
        "protocol": "jems.response.v1",
        "request_id": request_id,
        "status": status,
    }
    if status == "succeeded":
        response["result"] = result
    else:
        response["error"] = error
    return response


def _error(request_id: Optional[str], status: str, code: str, message: str, retryable: bool = False) -> dict:
    return _response(request_id, status, error={
        "code": code,
        "message": message,
        "retryable": retryable,
    })


def _validate_envelope(value: object) -> tuple[dict, Optional[str]]:
    request_id = value.get("request_id") if isinstance(value, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > _REQUEST_ID_MAX_LENGTH:
        request_id = None
    if not isinstance(value, dict):
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "Request must be a JSON object.")
    keys = set(value)
    if not _REQUIRED_ENVELOPE_KEYS.issubset(keys) or keys - _REQUIRED_ENVELOPE_KEYS - _OPTIONAL_ENVELOPE_KEYS:
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "Request envelope has missing or unsupported fields.")
    if value["protocol"] != "jems.request.v1":
        raise request_registry.RequestRegistryError("UNSUPPORTED_PROTOCOL", "Request protocol is not supported.")
    if request_id is None:
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "Request request_id must be a non-empty string.")
    if not isinstance(value["client"], str) or not _IDENTIFIER_RE.fullmatch(value["client"]):
        raise request_registry.RequestRegistryError("INVALID_CLIENT", "Client name is invalid.")
    if not isinstance(value["caller"], str) or not _IDENTIFIER_RE.fullmatch(value["caller"]):
        raise request_registry.RequestRegistryError("INVALID_CALLER", "Caller name is invalid.")
    if not isinstance(value["capability"], str):
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "Capability name must be a string.")
    if not isinstance(value["input"], dict):
        raise request_registry.RequestRegistryError("INVALID_INPUT", "Request input must be an object.")
    if "idempotency_key" in value and (
        not isinstance(value["idempotency_key"], str)
        or not value["idempotency_key"]
        or len(value["idempotency_key"]) > _IDEMPOTENCY_KEY_MAX_LENGTH
    ):
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "idempotency_key must be a non-empty string.")
    if "route" in value and (
        not isinstance(value["route"], str) or not _IDENTIFIER_RE.fullmatch(value["route"])
    ):
        raise request_registry.RequestRegistryError("INVALID_ENVELOPE", "route must be a valid logical route alias.")
    return value, request_id


def _target_error_response(output: str, request_id: str) -> Optional[dict]:
    try:
        value = json.loads(output)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("protocol") != "jems.response.v1" or value.get("request_id") != request_id:
        return None
    status = value.get("status")
    if status == "succeeded":
        if set(value) != {"protocol", "request_id", "status", "result"}:
            return None
        return value
    if status in {"rejected", "failed"} and set(value) == {"protocol", "request_id", "status", "error"}:
        error = value["error"]
        if (
            isinstance(error, dict)
            and set(error) == {"code", "message", "retryable"}
            and isinstance(error["code"], str)
            and error["code"]
            and isinstance(error["message"], str)
            and isinstance(error["retryable"], bool)
        ):
            return value
    return None


def _diagnostic_line(stderr: str, stdout: str, env: dict) -> Optional[str]:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    secret_values = sorted(
        {
            value for name, value in env.items()
            if _SENSITIVE_ENV_RE.search(name) and isinstance(value, str) and len(value) >= 4
        },
        key=len,
        reverse=True,
    )
    for value in secret_values:
        lines = [line.replace(value, "[REDACTED]") for line in lines]
    if not lines:
        return None
    return lines[-1][:500]


def _target_failure_message(stderr: str, stdout: str, returncode: int, env: dict) -> str:
    """Include one bounded diagnostic line and redact inherited secrets."""
    detail = _diagnostic_line(stderr, stdout, env)
    if detail is None:
        return f"The target request handler failed (exit code {returncode}; no diagnostic output)."
    return f"The target request handler failed ({detail})."


def _handler_path(root: Path, tool: str) -> Path:
    """A tool's request handler, or a synthesizer's when no tool by that name
    has one. A synthesizer is a target only when it ships its own
    `request_handler.py` (#aide's read operations, for example); the route,
    caller allowlist, and instance checks are the same as for a tool."""
    handler = root / "tools" / tool / "request_handler.py"
    if handler.is_file():
        return handler
    return root / "synthesizers" / tool / "request_handler.py"


def _worker_process(client: str, handler: Path, env: dict) -> Optional["hub_worker.WorkerProcess"]:
    """The target run in the client's persistent worker (hub_worker.py),
    when the host turned workers on and one answers; else None, and the
    caller starts a subprocess as before. Same environment, same input and
    output, same timeout."""
    if not hub_worker.enabled():
        return None
    try:
        return hub_worker.WorkerProcess(client, str(handler), str(handler.parent), env)
    except hub_worker.WorkerUnavailable:
        return None


# The text a target printed for the response _run_target_once last checked
# on this thread (a succeeded one only), so the request cache keeps that
# text as it is instead of encoding the parsed answer again (a dashboard's
# reads are megabytes of task records; encoding them again was a tenth of
# its broker time). Per thread: a dashboard's widgets call the broker from
# several threads at once.
_PRINTED = threading.local()


def _printed_response() -> Optional[str]:
    return getattr(_PRINTED, "text", None)


def _run_target(root: Path, tool: str, instance: str, envelope: dict, env: dict, timeout: int) -> dict:
    """Run one target (_run_target_once), noting its time when the host
    asks for a timing log (JEMS_HUB_TIMING_LOG, a file path; off by
    default): one JSON line per target run with the tool, capability,
    caller, time taken, and response size (the printed response's length,
    so the log does not encode the answer again), never inputs or results."""
    _PRINTED.text = None
    log_path = os.environ.get(TIMING_LOG_ENV, "")
    if not log_path:
        return _run_target_once(root, tool, instance, envelope, env, timeout)
    started = time.monotonic()
    response = _run_target_once(root, tool, instance, envelope, env, timeout)
    printed = _printed_response()
    _note_timing(log_path, {
        "at": round(time.time(), 3), "pid": os.getpid(), "tool": tool, "capability": envelope.get("capability"),
        "caller": envelope.get("caller"), "ms": int((time.monotonic() - started) * 1000),
        "status": response.get("status"),
        "bytes": len(printed) if printed is not None else len(json.dumps(response.get("result"), separators=(",", ":"))),
    })
    return response


TIMING_LOG_ENV = "JEMS_HUB_TIMING_LOG"


def _note_timing(path: str, line: dict) -> None:
    """Append one line to the timing log under an exclusive lock on
    `<path>.lock`, so handlers running side by side never lose or mix
    lines: on Windows an append from several processes at once is not
    atomic (fcntl.flock on POSIX, msvcrt.locking on Windows; see
    shared/data/file_lock.py). The log itself keeps its format, one JSON
    line per target run; the lock file is left beside it."""
    try:
        with FileLock(Path(path + ".lock")):
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
    except OSError:
        pass


def _run_target_once(root: Path, tool: str, instance: str, envelope: dict, env: dict, timeout: int) -> dict:
    """Spawn one tool's (or synthesizer's) request_handler.py with the
    envelope on stdin."""
    request_id = envelope["request_id"]
    handler = _handler_path(root, tool)
    if not handler.is_file():
        return _error(request_id, "failed", "TARGET_HANDLER_UNAVAILABLE", "The target request handler is unavailable.")
    env = dict(env)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env[TARGET_INSTANCE_ENV] = instance
    env[ACTIVE_CLIENT_ENV] = envelope["client"]
    try:
        worker = _worker_process(envelope["client"], handler, env)
        if worker is not None:
            stdout, stderr = worker.communicate(
                json.dumps(envelope, ensure_ascii=True, separators=(",", ":")), timeout=timeout)
            result = subprocess.CompletedProcess(
                worker.args, worker.returncode if worker.returncode is not None else -1, stdout, stderr)
        else:
            result = subprocess.run(
                [sys.executable, str(handler)],
                input=json.dumps(envelope, ensure_ascii=True, separators=(",", ":")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                cwd=str(handler.parent),
                env=env,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return _error(request_id, "failed", "TARGET_TIMEOUT", "The target request handler timed out.")
    except OSError:
        return _error(request_id, "failed", "TARGET_LAUNCH_FAILED", "The target request handler could not be started.")

    if result.returncode != 0:
        return _error(
            request_id, "failed", "TARGET_PROCESS_FAILED",
            _target_failure_message(result.stderr, result.stdout, result.returncode, env),
        )
    response = _checked_response(result.stdout, result.stderr, request_id, env)
    # A succeeded response is the printed text parsed and returned unchanged.
    _PRINTED.text = result.stdout.strip() if response.get("status") == "succeeded" else None
    return response


def _checked_response(output: str, stderr: str, request_id: str, env: dict) -> dict:
    """The target's response, checked, with its stderr diagnostic added to
    an error it returned."""
    response = _target_error_response(output, request_id)
    if response is None:
        return _error(request_id, "failed", "TARGET_PROTOCOL_ERROR", "The target returned an invalid response.")
    if response.get("status") in ("rejected", "failed"):
        # The target exited 0 (a normal, deliberate _reject()/_response()
        # call, not a crash) but still printed its own real diagnostic to
        # stderr first - see _diagnostic_line()'s own docstring for why
        # that line was previously discarded entirely on this path.
        diagnostic = _diagnostic_line(stderr, "", env)
        if diagnostic:
            response = dict(response)
            response["error"] = {**response["error"], "message": f"{response['error']['message']} ({diagnostic})"}
    return response


StreamCallback = Callable[[dict], object]


def _stop_target(process: "subprocess.Popen | hub_worker.WorkerProcess") -> None:
    """Close the target's stdout so its next write fails (it may stop
    cleanly), then kill it if it has not exited after a short grace."""
    try:
        process.stdout.close()
    except OSError:
        pass
    try:
        process.wait(timeout=STREAM_STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()


def _run_target_stream(root: Path, tool: str, instance: str, envelope: dict, env: dict, timeout: int,
                       on_event: StreamCallback) -> dict:
    """`_run_target` for a streaming capability: the target writes
    `jems.stream.v1` lines (stream_protocol.py). Each `delta` goes to
    `on_event` as it arrives; the `final` line's response is checked exactly
    as a non-streaming target's is and returned. The same timeout bounds
    the whole run. When `on_event` raises, the caller has stopped: the
    target is stopped too and the result is STREAM_CANCELLED."""
    request_id = envelope["request_id"]
    handler = _handler_path(root, tool)
    if not handler.is_file():
        return _error(request_id, "failed", "TARGET_HANDLER_UNAVAILABLE", "The target request handler is unavailable.")
    env = dict(env)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env[TARGET_INSTANCE_ENV] = instance
    env[ACTIVE_CLIENT_ENV] = envelope["client"]
    env[stream_protocol.STREAM_ENV] = stream_protocol.PROTOCOL
    try:
        process = _worker_process(envelope["client"], handler, env) or subprocess.Popen(
            [sys.executable, str(handler)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", cwd=str(handler.parent), env=env,
        )
    except OSError:
        return _error(request_id, "failed", "TARGET_LAUNCH_FAILED", "The target request handler could not be started.")

    stderr_parts: list = []
    reader = threading.Thread(target=lambda: stderr_parts.append(process.stderr.read()), daemon=True)
    reader.start()
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        process.kill()

    timer = threading.Timer(timeout, on_timeout)
    timer.daemon = True
    timer.start()
    final: Optional[dict] = None
    outcome = None
    try:
        try:
            process.stdin.write(json.dumps(envelope, ensure_ascii=True, separators=(",", ":")))
            process.stdin.close()
        except OSError:
            pass
        for line in process.stdout:
            if not line.strip():
                continue
            event = stream_protocol.parse_line(line, request_id) if final is None else None
            if event is None:
                outcome = "protocol"
                break
            if event["event"] == stream_protocol.FINAL:
                final = event["response"]
                continue
            try:
                on_event({"event": stream_protocol.DELTA, "text": event["text"]})
            except Exception:  # noqa: BLE001 - any failure in the caller's callback means it has stopped listening
                outcome = "cancelled"
                break
    except (OSError, ValueError):
        pass  # stdout closed by the timeout's kill
    finally:
        if outcome is not None:
            _stop_target(process)
        process.wait()
        timer.cancel()
        reader.join(5)
        for pipe in (process.stdout, process.stderr):
            try:
                pipe.close()
            except OSError:
                pass
    stderr = "".join(stderr_parts)
    if timed_out.is_set():
        return _error(request_id, "failed", "TARGET_TIMEOUT", "The target request handler timed out.")
    if outcome == "cancelled":
        return _error(request_id, "failed", "STREAM_CANCELLED", "The caller stopped the stream.")
    if outcome == "protocol":
        return _error(request_id, "failed", "TARGET_PROTOCOL_ERROR", "The target returned an invalid stream line.")
    if process.returncode != 0:
        return _error(
            request_id, "failed", "TARGET_PROCESS_FAILED",
            _target_failure_message(stderr, "", process.returncode, env),
        )
    if final is None:
        return _error(request_id, "failed", "TARGET_PROTOCOL_ERROR", "The target returned an invalid response.")
    return _checked_response(json.dumps(final), stderr, request_id, env)


def _check_batch_routes(envelope: dict, capability: dict, route: dict, clients_root: Optional[Path],
                        registry: dict) -> None:
    """A `batch` write may do only what its rows' single writes may: the
    caller must also be allowed each single write it stands for, on the same
    route, reaching the same instance. So a batch route never grants more
    than the single routes beside it."""
    rows = request_registry.batch_rows(capability, envelope["input"])
    for name in dict.fromkeys(name for name, _row in rows or ()):
        single = request_registry.resolve_client_route(
            envelope["client"], request_registry.find_capability(name, registry), envelope["caller"],
            clients_root, route_alias=envelope.get("route"), registry=registry)
        if (single["target_tool"], single["target_instance"]) != (route["target_tool"], route["target_instance"]):
            raise request_registry.RequestRegistryError(
                "CALLER_NOT_ALLOWED",
                f"{capability['name']} must reach the same instance as {name} for this caller and route.")


def _record_audit(root: Path, envelope: dict, capability: dict, route: Optional[dict], response: dict,
                  mode: str, ctx: dict, settings: dict, started: float,
                  clients_root: Optional[Path] = None, registry: Optional[dict] = None) -> None:
    """Hand the call's event to the client's #audit instance. The call itself
    has already happened, so a failure here is reported on stderr and never
    changes the caller's response. A `batch` write that succeeded is
    recorded as one event per row, each exactly as the single write it
    stands for would be (`_batch_events`), and handed over in one
    `audit.record_events` call."""
    duration = int((time.monotonic() - started) * 1000)
    events = _batch_events(envelope, capability, route, response, ctx, settings, duration, registry)
    if events is None:
        events = [audit_capture.build_event(envelope, capability, route, response, mode, ctx, duration)]
    if not events:
        return
    if len(events) > 1:
        outcome = _send_audit(root, envelope, "audit.record_events", {"events": events}, ctx, settings, clients_root)
        if outcome.get("status") == "succeeded":
            return
        if (outcome.get("error") or {}).get("code") != "UNKNOWN_CAPABILITY":
            _audit_failed(capability["name"], outcome)
            return
    for event in events:
        outcome = _send_audit(root, envelope, "audit.record_event", {"event": event}, ctx, settings, clients_root)
        if outcome.get("status") != "succeeded":
            _audit_failed(capability["name"], outcome)


def _batch_events(envelope: dict, capability: dict, route: Optional[dict], response: dict, ctx: dict,
                  settings: dict, duration: int, registry: Optional[dict]) -> Optional[list]:
    """A succeeded `batch` write's events, one per row, each built as its
    single write's own (its capability, input, and result, so the same
    hashes and ids), and left out where the client's capture leaves that
    single write out. None when the call is not a succeeded batch with one
    result per row: it is then recorded as itself."""
    rows = request_registry.batch_rows(capability, envelope.get("input"))
    result = response.get("result") if response.get("status") == "succeeded" else None
    results = result.get(capability["batch"]["items"]) if isinstance(result, dict) and rows is not None else None
    if not isinstance(results, list) or len(results) != len(rows):
        return None
    events = []
    for (name, row_input), row_result in zip(rows, results):
        single = request_registry.find_capability(name, registry)
        mode = audit_capture.capture_mode(settings, single, envelope["caller"], row_input)
        if mode:
            events.append(audit_capture.build_event(
                {**envelope, "capability": name, "input": row_input}, single, route,
                {"status": "succeeded", "result": row_result}, mode, ctx, duration))
    return events


def _send_audit(root: Path, envelope: dict, capability: str, input_data: dict, ctx: dict, settings: dict,
                clients_root: Optional[Path]) -> dict:
    audit_envelope = {
        "protocol": "jems.request.v1",
        "request_id": f"audit-{uuid.uuid4().hex}",
        "client": envelope["client"],
        "caller": audit_capture.AUDIT_CALLER,
        "capability": capability,
        "input": input_data,
    }
    env = secret_scope.handler_env(
        os.environ, client=envelope["client"], tool=audit_capture.AUDIT_TOOL, instance=settings["instance"],
        clients_root=clients_root or request_registry.CLIENTS_ROOT, caller=audit_capture.AUDIT_CALLER,
        capability="audit.record_event", path="audit",
        minimum=secret_scope.caller_minimum(envelope["caller"]),
    )
    audit_capture.child_env(env, ctx)
    return _run_target(root, audit_capture.AUDIT_TOOL, settings["instance"], audit_envelope, env, TARGET_TIMEOUT_SECONDS)


def _audit_failed(name: str, outcome: dict) -> None:
    error = outcome.get("error") or {}
    print(f"#hub audit capture failed for {name}: {error.get('code')}: {error.get('message')}", file=sys.stderr)


def _iam_held(root: Path, envelope: dict, gate: dict, ctx: dict, email: str, keys: list, kind: str,
              clients_root: Optional[Path] = None, registry: Optional[dict] = None):
    """Ask the client's #iam (its handler, at the gate's instance), in one
    call, which of `keys` `email` holds (`iam.check_permission` with
    `permissions`). Returns the held key, or None; any failure is None."""
    if not isinstance(email, str) or "@" not in email:
        return None
    check = {
        "protocol": "jems.request.v1", "request_id": f"gate-{uuid.uuid4().hex}", "client": envelope["client"],
        "caller": envelope["caller"], "capability": "iam.check_permission",
        "input": {"email": email, "permissions": list(keys), "principal_kind": kind},
    }
    # Scoped like any other target (secret_scope.py): #iam's own grant only.
    env = secret_scope.handler_env(
        os.environ, client=envelope["client"], tool="iam", instance=gate["iam_instance"],
        clients_root=clients_root or request_registry.CLIENTS_ROOT, caller=envelope["caller"],
        capability=check["capability"], registry=registry,
        minimum=secret_scope.caller_minimum(envelope["caller"]),
    )
    audit_capture.child_env(env, ctx)
    outcome = _run_target(root, "iam", gate["iam_instance"], check, env, TARGET_TIMEOUT_SECONDS)
    result = outcome.get("result") if outcome.get("status") == "succeeded" else None
    if not isinstance(result, dict) or result.get("allowed") is not True:
        return None
    held = result.get("held")
    return held if isinstance(held, str) and held in keys else None


# Clients this process has already warned about enforcing without the
# hub worker (permission_gate.worker_warning), so it says so once.
_WARNED_NO_WORKER: set = set()


def _warn_without_worker(client: str) -> None:
    if client in _WARNED_NO_WORKER or hub_worker.enabled():
        return
    _WARNED_NO_WORKER.add(client)
    print(f"WARNING: {permission_gate.worker_warning([client])}", file=sys.stderr)


def handle_request(
    value: object,
    *,
    manifest_path: Optional[Path] = None,
    clients_root: Optional[Path] = None,
    jems_root: Optional[Path] = None,
    on_event: Optional[StreamCallback] = None,
) -> dict:
    """Validate, authorize, and dispatch a request to its fixed tool handler,
    then record it in the client's audit log when its config says so
    (audit_capture.py).

    `on_event` (optional) asks for a stream: for a capability the manifest
    marks `"stream": true`, each chunk the target writes is passed to it as
    `{"event": "delta", "text": ...}` while the target runs
    (stream_protocol.py). The return value is the same final response
    either way, checked and audited the same way. For any other capability,
    or without `on_event`, nothing changes."""
    started = time.monotonic()
    request_id = value.get("request_id") if isinstance(value, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > _REQUEST_ID_MAX_LENGTH:
        request_id = None
    root = jems_root or JEMS_ROOT
    capability = route = audit = None
    try:
        envelope, request_id = _validate_envelope(value)
        ctx = audit_capture.context(envelope)
        registry = request_registry.shared_registry(manifest_path)
        capability = request_registry.find_capability(envelope["capability"], registry)
        settings = audit_capture.capture_settings(clients_root or request_registry.CLIENTS_ROOT, envelope["client"])
        mode = audit_capture.capture_mode(settings, capability, envelope["caller"], envelope["input"])
        if mode:
            audit = (mode, ctx, settings)
        request_registry.validate_input(capability, envelope["input"])
        route = request_registry.resolve_client_route(
            envelope["client"], capability, envelope["caller"], clients_root,
            route_alias=envelope.get("route"), registry=registry,
        )
        _check_batch_routes(envelope, capability, route, clients_root, registry)
    except audit_capture.CaptureError as e:
        return _error(request_id, "rejected", "INVALID_ENVELOPE", str(e))
    except permission_gate.GateConfigError as e:
        return _error(request_id, "failed", "INVALID_CLIENT_CONFIG", str(e))
    except request_registry.RequestRegistryError as e:
        response = _error(request_id, "rejected", e.code, str(e))
        if audit:
            _record_audit(root, envelope, capability, None, response, *audit, started, clients_root)
        return response
    except OSError:
        return _error(request_id, "failed", "CONFIG_READ_FAILED", "Request registry or client configuration could not be read.")

    # Defence in depth for writes (permission_gate.py): the person (or the
    # declared service) must hold what the capability requires.
    try:
        gate = permission_gate.gate_settings(clients_root or request_registry.CLIENTS_ROOT, envelope["client"])
    except (OSError, ValueError) as e:
        gate = None
        response = _error(request_id, "failed", "INVALID_CLIENT_CONFIG", f"Permission gate: {e}")
        if audit:
            _record_audit(root, envelope, capability, route, response, *audit, started, clients_root)
        return response
    if gate and permission_gate.required(capability):
        if gate["mode"] == "enforce":
            _warn_without_worker(envelope["client"])
        allowed, why = permission_gate.decide(
            gate, capability, envelope["caller"], ctx,
            lambda email, keys, kind: _iam_held(root, envelope, gate, ctx, email, keys, kind,
                                                clients_root=clients_root, registry=registry))
        if not allowed and gate["mode"] == "enforce":
            response = _error(request_id, "rejected", "PERMISSION_DENIED", why)
            if audit:
                _record_audit(root, envelope, capability, route, response, *audit, started, clients_root)
            return response
        if not allowed:
            print(f"#hub permission gate (log only) would refuse {capability['name']}: {why}", file=sys.stderr)

    # The target sees only the base envelope; actor and via travel in its
    # environment, so its own hub calls inherit them.
    target_envelope = {k: v for k, v in envelope.items() if k not in audit_capture.ENVELOPE_KEYS}
    timeout = MAILBOX_SWEEP_TIMEOUT_SECONDS if envelope["capability"] == "messages.sweep_messages" else TARGET_TIMEOUT_SECONDS
    # The page request's read cache (request_cache.py): a plain, unaudited
    # read asked again in the same request reuses the first answer; any
    # other call empties the cache and runs without it.
    cache = request_cache.directory()
    streaming = on_event is not None and request_registry.capability_streams(capability)
    dry_read = request_cache.dry_run_read(envelope)
    plain_read = cache is not None and not audit and not streaming and (
        request_cache.cacheable(capability) or dry_read)
    cached_read = plain_read and request_cache.keeps_answer(envelope["capability"]) and not dry_read
    # An #iam check runs every time (it may record an #audit event); it
    # neither uses nor empties the cache, and #iam keeps the person's
    # look-up itself (tools/iam/access_cache.py). So does a dry run that
    # only reads (request_cache.dry_run_read).
    passed_read = plain_read and not cached_read
    # The same read asked side by side (a dashboard's widgets, reports, and
    # alerts) waits for the first one and takes its answer, so the store is
    # read once (request_cache.claim).
    entry = generation = flight = None
    kind = request_cache.scope(envelope)
    if cached_read:
        entry = request_cache.key(envelope, route, ctx)
        hit = request_cache.lookup(cache, entry, request_id, kind)
        if hit is not None:
            return hit
    # The handler's environment is scoped to what its target is granted
    # (secret_scope.py; log-only unless JEMS_SECRET_SCOPE says otherwise).
    # Built after the first cache lookup, so a cache hit spawns nothing and
    # logs nothing.
    env = secret_scope.handler_env(
        os.environ, client=envelope["client"], tool=route["target_tool"], instance=route["target_instance"],
        clients_root=clients_root or request_registry.CLIENTS_ROOT, caller=envelope["caller"],
        capability=envelope["capability"], registry=registry,
        minimum=secret_scope.caller_minimum(envelope["caller"]),
    )
    audit_capture.child_env(env, ctx)
    if cached_read:
        flight = request_cache.claim(cache, entry, envelope["capability"])
        if flight is not None:
            # Another process may have kept it while this one waited or
            # took the lock.
            hit = request_cache.lookup(cache, entry, request_id, kind)
            if hit is not None:
                flight.release()
                return hit
        # The target's processes see this read as held (whether or not it
        # waits for others): a read of the same key inside them runs rather
        # than waits, and one of the #audit log marks it (mark_log).
        request_cache.hold(env, entry)
        generation = request_cache.generation(cache, kind)
    elif cache is not None and not passed_read:
        request_cache.invalidate(cache, envelope["capability"])
        request_cache.without_cache(env)
    if cache is not None and request_cache.touches_log(envelope["capability"]):
        # Before it runs, so the reads it is part of are not kept unbound.
        request_cache.mark_log(cache, entry)
    # Any write, with or without a request cache, tells every request on
    # this host that a person's access may have changed (before it runs
    # and after), so none keeps an #iam answer looked up before it
    # (request_cache.note_write, tools/iam/access_cache.py).
    writes = not request_cache.cacheable(capability) and not dry_read
    # A declared write also tells pages that their data may have changed
    # (request_cache.note_data_write; the webapp's cached dashboards and
    # their live polls), unless it is a dry run (`commit` false), which
    # writes nothing: Manage asks "what Automatic steps are due?" that way
    # on every render, and a changed data version after each one would
    # have it fetched again every few seconds.
    data_write = capability.get("effect") == "write" and envelope["input"].get("commit") is not False
    if writes:
        request_cache.note_write(envelope["capability"], cache)
    if data_write:
        request_cache.note_data_write(envelope["capability"], cache)
    try:
        if streaming:
            response = _run_target_stream(
                root, route["target_tool"], route["target_instance"], target_envelope, env, timeout, on_event)
        else:
            response = _run_target(root, route["target_tool"], route["target_instance"], target_envelope, env, timeout)
        if cached_read:
            request_cache.store(cache, entry, generation, response, kind,
                                printed=None if streaming else _printed_response())
        elif cache is not None and not passed_read:
            request_cache.invalidate(cache, envelope["capability"])
    finally:
        if writes:
            request_cache.note_write(envelope["capability"], cache)
        if data_write:
            request_cache.note_data_write(envelope["capability"], cache)
        if flight is not None:
            flight.release()
    if audit:
        _record_audit(root, envelope, capability, route, response, *audit, started, clients_root, registry)
    return response


def handle_json(raw_request: str, **kwargs) -> dict:
    """Decode one stdin JSON value and return a protocol-shaped response."""
    try:
        request = json.loads(raw_request)
    except json.JSONDecodeError:
        return _error(None, "rejected", "INVALID_JSON", "Request is not valid JSON.")
    return handle_request(request, **kwargs)
