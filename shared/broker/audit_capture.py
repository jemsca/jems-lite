"""#hub's automatic audit capture: which calls to record, and the event.

Every capability call passes through `request_broker.handle_request()`, so
#hub records committed writes there, once, instead of each tool calling
#audit itself. This module holds the decisions; the broker only calls
`capture_mode()` before dispatch and `build_event()` after, then hands the
event to the client's #audit instance (`audit.record_event`, caller `hub`).

It also carries who is acting. A request may name its `actor` (the #iam
identity or service), `on_behalf_of`, and `via` (channel, app, version,
device). The broker takes them off the envelope before the target sees it
(handlers accept only the base envelope), and passes them to the target's
process in environment variables, so a nested hub call made by that tool
inherits the same actor, via, and correlation id.

Client config, `jems.json` `tools.audit.capture`:

    {"enabled": true, "instance": "main", "reads": false, "dry_runs": false,
     "exclude": ["tables.read_table"]}
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

ACTOR_ENV = "JEMS_AUDIT_ACTOR"
ON_BEHALF_OF_ENV = "JEMS_AUDIT_ON_BEHALF_OF"
VIA_ENV = "JEMS_AUDIT_VIA"
CORRELATION_ENV = "JEMS_AUDIT_CORRELATION_ID"
ENVELOPE_KEYS = {"actor", "on_behalf_of", "via"}
AUDIT_TOOL = "audit"
AUDIT_CALLER = "hub"

ACTOR_KINDS = {"human", "agent", "service", "device"}
VIA_KEYS = {"channel", "app", "version", "device"}
VIA_CHANNELS = {"webapp", "app", "assistant", "sweep", "cli", "scheduler", "hub", "api"}
_CAPTURE_KEYS = {"enabled", "instance", "reads", "dry_runs", "exclude"}
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_TEXT_RE = re.compile(r"^[^\x00-\x1f]{1,256}$")
_ID_KEY_RE = re.compile(r"^(?:id|ids|[a-z0-9_]+_ids?|table|folder|filename|page_key|asset_key|bucket)$")
_MAX_PIPE_STRING = 2000
_MAX_IDS = 20


class CaptureError(ValueError):
    """An actor, on_behalf_of, or via field the broker cannot accept."""


# Who and through what -------------------------------------------------

def principal(value: Any, field: str) -> Optional[Dict[str, str]]:
    if value is None:
        return None
    if isinstance(value, str):
        kind, sep, ident = value.partition(":")
        value = {"kind": kind, "id": ident} if sep else None
    if (not isinstance(value, dict) or set(value) != {"kind", "id"} or value["kind"] not in ACTOR_KINDS
            or not isinstance(value["id"], str) or not _TEXT_RE.fullmatch(value["id"])):
        raise CaptureError(f"{field} must be {{kind, id}} with kind one of {sorted(ACTOR_KINDS)}.")
    return {"kind": value["kind"], "id": value["id"]}


def via(value: Any) -> Optional[Dict[str, str]]:
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) - VIA_KEYS
            or not all(isinstance(v, str) and _TEXT_RE.fullmatch(v) and len(v) <= 128 for v in value.values())
            or value.get("channel", "hub") not in VIA_CHANNELS):
        raise CaptureError("via accepts channel, app, version, and device, as short strings.")
    return dict(value)


def _from_env(name: str, parse, field: Optional[str] = None):
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        value = json.loads(raw) if raw.lstrip().startswith("{") else raw
        return parse(value, field) if field else parse(value)
    except (CaptureError, json.JSONDecodeError):
        return None


def context(envelope: dict) -> Dict[str, Any]:
    """The request's actor, on_behalf_of, via, and correlation id: the
    envelope's own, else the ones this process inherited."""
    return {
        "actor": principal(envelope["actor"], "actor") if "actor" in envelope else _from_env(ACTOR_ENV, principal, "actor"),
        "on_behalf_of": (principal(envelope["on_behalf_of"], "on_behalf_of") if "on_behalf_of" in envelope
                         else _from_env(ON_BEHALF_OF_ENV, principal, "on_behalf_of")),
        "via": via(envelope["via"]) if "via" in envelope else _from_env(VIA_ENV, via),
        "correlation_id": (os.environ.get(CORRELATION_ENV) or envelope["request_id"])[:128],
    }


def child_env(env: dict, ctx: Dict[str, Any]) -> None:
    """Hand the context to the target's process, for its own hub calls."""
    for name, key in ((ACTOR_ENV, "actor"), (ON_BEHALF_OF_ENV, "on_behalf_of"), (VIA_ENV, "via")):
        if ctx.get(key):
            env[name] = json.dumps(ctx[key], separators=(",", ":"))
        else:
            env.pop(name, None)
    env[CORRELATION_ENV] = ctx["correlation_id"]


# What to record -------------------------------------------------------

_settings_cache: Dict[str, tuple] = {}


def capture_settings(clients_root: Path, client: str) -> Optional[Dict[str, Any]]:
    """`tools.audit.capture` from the client's jems.json, cached until the
    file changes, so a call costs one stat when nothing changed."""
    path = Path(clients_root) / client / "jems.json"
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _settings_cache.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    settings = None
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
        capture = ((config.get("tools") or {}).get("audit") or {}).get("capture")
        if isinstance(capture, dict) and capture.get("enabled") is True:
            if set(capture) - _CAPTURE_KEYS or not _IDENTIFIER_RE.fullmatch(str(capture.get("instance", ""))):
                raise CaptureError("tools.audit.capture has unsupported keys or no valid instance.")
            settings = capture
    except (OSError, ValueError, AttributeError):
        settings = None
    _settings_cache[key] = (stamp, settings)
    return settings


def capture_mode(settings: Optional[dict], capability: dict, caller: str, input_data: Any) -> Optional[str]:
    """`commit`, `dry_run`, or `read` when this call is recorded; else None.

    A write whose schema has a `commit` flag is a dry run unless the input
    sets `commit: true`; dry runs are recorded only with `dry_runs: true`,
    and always as `dry_run`, never as a commit. #audit's own calls, and calls
    #audit makes (its table writes), are never recorded."""
    if not settings:
        return None
    if caller == AUDIT_TOOL or capability["target_tool"] == AUDIT_TOOL:
        return None
    if capability["name"] in (settings.get("exclude") or []):
        return None
    if capability.get("effect", "write") == "read":
        return "read" if settings.get("reads") is True else None
    if "commit" in capability["input_schema"].get("properties", {}):
        committed = isinstance(input_data, dict) and input_data.get("commit") is True
        if not committed:
            return "dry_run" if settings.get("dry_runs") is True else None
    return "commit"


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("ascii")
    ).hexdigest()


def _shrink(value: Any, depth: int = 0) -> Any:
    """Keep the pipe to #audit small: big strings become a digest here;
    #audit applies the real redaction rules."""
    if depth > 6:
        return {"sha256": _digest(value)}
    if isinstance(value, dict):
        return {k: _shrink(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_shrink(v, depth + 1) for v in value[:50]]
    if isinstance(value, str) and len(value) > _MAX_PIPE_STRING:
        return {"sha256": hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest(), "length": len(value)}
    return value


def _ids(*sources: Any) -> Dict[str, Any]:
    ids: Dict[str, Any] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if not _ID_KEY_RE.fullmatch(key) or key in ids:
                continue
            if isinstance(value, (str, int)) and not isinstance(value, bool) and len(str(value)) <= 256:
                ids[key] = value
            elif isinstance(value, list) and all(isinstance(v, (str, int)) for v in value):
                ids[key] = [v for v in value[:_MAX_IDS] if len(str(v)) <= 256]
    return ids


def build_event(envelope: dict, capability: dict, route: Optional[dict], response: dict,
                mode: str, ctx: Dict[str, Any], duration_ms: int) -> Dict[str, Any]:
    status = response.get("status", "failed")
    result = response.get("result") if status == "succeeded" else None
    error = response.get("error") if status != "succeeded" else None
    hint = result.get("_audit") if isinstance(result, dict) and isinstance(result.get("_audit"), dict) else {}
    input_data = envelope.get("input") if isinstance(envelope.get("input"), dict) else {}
    target = {"tool": capability["target_tool"], "ids": _ids(input_data, result) or None}
    if route:
        target["tool"], target["instance"] = route["target_tool"], route["target_instance"]
    if envelope.get("route"):
        target["route"] = envelope["route"]
    event = {
        "action": "capability",
        "actor": ctx.get("actor") or {"kind": "service", "id": envelope["caller"]},
        "on_behalf_of": ctx.get("on_behalf_of"),
        "via": ctx.get("via"),
        "caller": envelope["caller"],
        "capability": capability["name"],
        "target": {k: v for k, v in target.items() if v is not None},
        "mode": mode,
        "outcome": {"status": status, "code": (error or {}).get("code")},
        "input_hash": _digest(input_data),
        "result_hash": _digest(result) if result is not None else None,
        "before_hash": hint.get("before_hash"),
        "after_hash": hint.get("after_hash"),
        "diff": _shrink(hint["diff"]) if isinstance(hint.get("diff"), dict) else (
            {"input": _shrink(input_data)} if mode != "read" else None),
        "request_id": envelope["request_id"],
        "correlation_id": ctx.get("correlation_id"),
        "duration_ms": max(0, int(duration_ms)),
    }
    if event["outcome"]["code"] is None:
        del event["outcome"]["code"]
    return {k: v for k, v in event.items() if v is not None}
