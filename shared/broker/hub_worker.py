"""The persistent #hub worker: warm Python processes that run hub targets and webapp scripts without starting a new interpreter for each one."""

from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import select
import signal
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

ENABLE_ENV = "JEMS_HUB_WORKER"
DIR_ENV = "JEMS_HUB_WORKER_DIR"
MAX_REQUESTS_ENV = "JEMS_HUB_WORKER_MAX_REQUESTS"
IDLE_ENV = "JEMS_HUB_WORKER_IDLE_SECONDS"
PRELOAD_ENV = "JEMS_HUB_WORKER_PRELOAD"
CHECK_ENV = "JEMS_HUB_WORKER_CHECK_SECONDS"
CLIENT_ENV = "JEMS_HUB_WORKER_CLIENT"
DEFAULT_MAX_REQUESTS = 20000
DEFAULT_IDLE_SECONDS = 900
FINGERPRINT_EVERY_SECONDS = 2.0
STOP_GRACE_SECONDS = 2.0
CONNECT_TIMEOUT_SECONDS = 1.0
# How long a caller waits for the worker to accept a request (fork and
# report the process id). A worker that does not answer in time is treated
# as unavailable, and the caller starts a subprocess instead.
HANDSHAKE_TIMEOUT_SECONDS = 5.0
# A wait with no timeout of its own never waits forever: it uses this,
# the broker's own limit for one target (request_broker.TARGET_TIMEOUT_SECONDS
# is 180; the mailbox sweep's 300 is passed explicitly).
DEFAULT_WAIT_SECONDS = 300.0
MAX_ROUTING_LINE = 2048
MAX_HEADER = 4 * 1024 * 1024
# How long a connection process waits for its caller to send the request.
REQUEST_READ_TIMEOUT_SECONDS = 30.0

JEMS_ROOT = next(p for p in Path(__file__).resolve().parents if (p / "requests" / "manifest.json").exists())
_CLIENT_RE_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_-")

# The zygote keeps only these variables: nothing secret, only what Python
# and the engine need to start. A request brings its own environment.
_ZYGOTE_ENV_KEEP = {"PATH", "HOME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT",
                    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "VIRTUAL_ENV",
                    "JEMS_CLIENTS_ROOT", ENABLE_ENV, DIR_ENV, MAX_REQUESTS_ENV, IDLE_ENV, PRELOAD_ENV, CHECK_ENV}

# Libraries most handlers import; loading them once is most of the saving.
PRELOAD_MODULES = (
    "json", "re", "uuid", "hashlib", "datetime", "decimal", "threading", "subprocess", "urllib.request",
    "urllib.parse", "http.client", "email", "email.utils", "csv", "sqlite3", "zoneinfo", "logging",
    "requests", "cryptography.fernet",
    "shared.broker.request_registry", "shared.broker.audit_capture", "shared.broker.stream_protocol",
    "shared.broker.permission_gate", "shared.broker.request_broker", "shared.broker.hub_request_client",
    "shared.config.i18n",
)

# Tools whose handler modules are loaded once in their own warm process
# ("jems.json"-free at import, and no environment read at import; checked
# when added). Others are forked from the base process and import their
# own modules per request, which is still correct, only slower.
PRELOAD_TOOLS = ("tables", "iam", "tasks", "widgets", "schedule", "calendar", "filter", "faq", "aide",
                 "ai", "audit", "search", "locations", "groups", "alerts", "emergency", "reports")


class WorkerUnavailable(Exception):
    """No worker answered; the caller uses a subprocess."""


# Shared helpers --------------------------------------------------------

def enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(ENABLE_ENV, "").strip().lower() in ("on", "1", "true") and hasattr(socket, "AF_UNIX") \
        and hasattr(os, "fork")


def valid_client(client: object) -> bool:
    return isinstance(client, str) and 0 < len(client) <= 64 and client[0].isalpha() \
        and set(client) <= _CLIENT_RE_CHARS


def run_dir(environ=None) -> Path:
    """Per host user and clients root, so two roots on one host never
    share a worker."""
    env = os.environ if environ is None else environ
    if env.get(DIR_ENV):
        return Path(env[DIR_ENV])
    root = env.get("JEMS_CLIENTS_ROOT", "")
    tag = hashlib.sha256(root.encode("utf-8")).hexdigest()[:10]
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(os.environ.get("TMPDIR", "."))
    return base / f"jems-hub-{os.getuid() if hasattr(os, 'getuid') else 0}-{tag}"


def socket_path(client: str, environ=None) -> Path:
    return run_dir(environ) / f"{client}.sock"


def resolve_timeout(timeout: Optional[float]) -> float:
    """A positive number of seconds: the given one, else DEFAULT_WAIT_SECONDS.
    Nothing in the worker waits without a limit."""
    if timeout is None or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return DEFAULT_WAIT_SECONDS
    return float(timeout)


def _frame(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack(">I", len(payload)) + payload


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    out = bytearray()
    while len(out) < size:
        chunk = sock.recv(size - len(out))
        if not chunk:
            raise EOFError("connection closed")
        out += chunk
    return bytes(out)


def _read_frame(sock: socket.socket):
    head = _recv_exact(sock, 5)
    return head[:1], _recv_exact(sock, struct.unpack(">I", head[1:])[0])


def _peer_is_us(sock: socket.socket) -> bool:
    if not hasattr(socket, "SO_PEERCRED"):
        return True  # macOS: the 0700 directory is the boundary
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid == os.getuid()


# Caller side ------------------------------------------------------------

def _connect(client: str, environ=None) -> socket.socket:
    if not enabled(environ) or not valid_client(client):
        raise WorkerUnavailable("off")
    path = socket_path(client, environ)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(CONNECT_TIMEOUT_SECONDS)
    try:
        sock.connect(str(path))
    except OSError as error:
        sock.close()
        raise WorkerUnavailable(f"no worker: {error.__class__.__name__}") from error
    sock.settimeout(None)
    return sock


class WorkerProcess:
    """A request running in a client's worker, shaped like the parts of
    `subprocess.Popen` the broker uses: `stdin`, `stdout`, `stderr` (text,
    real pipes), `pid`, `returncode`, `wait()`, `poll()`, and `kill()`."""

    def __init__(self, client: str, script: str, cwd: str, env: Dict[str, str], argv: Optional[List[str]] = None,
                 environ=None):
        sock = _connect(client, environ)
        pipes = [os.pipe() for _ in range(3)]
        child_ends = [pipes[0][0], pipes[1][1], pipes[2][1]]
        try:
            sock.sendall((json.dumps({"v": 1, "kind": "fds", "script": script}) + "\n").encode("utf-8"))
            header = json.dumps({"cwd": cwd, "env": env, "argv": argv or []}).encode("utf-8")
            socket.send_fds(sock, [struct.pack(">I", len(header)) + header], child_ends)
            sock.settimeout(HANDSHAKE_TIMEOUT_SECONDS)  # a worker that never answers is unavailable
            kind, payload = _read_frame(sock)
            sock.settimeout(None)
            if kind != b"p":
                raise WorkerUnavailable(json.loads(payload or b"{}").get("error", "refused"))
        except (OSError, EOFError, ValueError) as error:
            for read_end, write_end in pipes:
                os.close(read_end)
                os.close(write_end)
            sock.close()
            raise WorkerUnavailable(f"worker refused: {error}") from error
        except WorkerUnavailable:
            for read_end, write_end in pipes:
                os.close(read_end)
                os.close(write_end)
            sock.close()
            raise
        for fd in child_ends:
            os.close(fd)
        self.pid = int(json.loads(payload)["pid"])
        self._sock = sock
        self.returncode: Optional[int] = None
        self.stdin = io.open(pipes[0][1], "w", encoding="utf-8")
        self.stdout = io.open(pipes[1][0], "r", encoding="utf-8")
        self.stderr = io.open(pipes[2][0], "r", encoding="utf-8")
        self.args = [script]

    def _read_exit(self, timeout: Optional[float]) -> int:
        """The exit code, waiting at most `timeout` (resolved, never
        unbounded); socket.timeout when it has not come by then."""
        if self.returncode is not None:
            return self.returncode
        self._sock.settimeout(resolve_timeout(timeout))
        try:
            kind, payload = _read_frame(self._sock)
            code = int(json.loads(payload)["exit"]) if kind == b"x" else -1
        except socket.timeout:
            raise
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            code = -1  # the worker went away: report a failure, never hang
        self.returncode = code
        self._sock.close()
        return code

    def poll(self) -> Optional[int]:
        if self.returncode is None:
            ready, _, _ = select.select([self._sock], [], [], 0)
            if ready:
                self._read_exit(CONNECT_TIMEOUT_SECONDS)
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        """Like Popen.wait, except that no timeout means DEFAULT_WAIT_SECONDS,
        not forever; on expiry the request is killed and
        `subprocess.TimeoutExpired` raised."""
        import subprocess
        limit = resolve_timeout(timeout)
        try:
            return self._read_exit(limit)
        except socket.timeout as error:
            self.kill()
            raise subprocess.TimeoutExpired(self.args, limit) from error

    def kill(self) -> None:
        if self.returncode is None:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    terminate = kill

    def communicate(self, input: Optional[str] = None, timeout: Optional[float] = None):
        """stdout and stderr, like Popen.communicate; on a timeout the
        process is killed and `subprocess.TimeoutExpired` raised."""
        import subprocess
        import threading
        out: list = []
        err: list = []
        readers = [threading.Thread(target=lambda: out.append(self.stdout.read()), daemon=True),
                   threading.Thread(target=lambda: err.append(self.stderr.read()), daemon=True)]
        for reader in readers:
            reader.start()
        try:
            if input:
                self.stdin.write(input)
            self.stdin.close()
        except OSError:
            pass
        limit = resolve_timeout(timeout)
        deadline = time.monotonic() + limit
        for reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        if any(reader.is_alive() for reader in readers):
            self.kill()
            for reader in readers:
                reader.join(5)
            try:
                self.wait(5)
            except subprocess.TimeoutExpired:
                pass
            raise subprocess.TimeoutExpired(self.args, limit)
        self.wait(max(0.1, deadline - time.monotonic()))
        self.stdout.close()
        self.stderr.close()
        return "".join(out), "".join(err)


def ping(client: str, environ=None) -> Optional[dict]:
    """The worker's health: pid, client, requests served, uptime; None
    when no worker answers."""
    try:
        sock = _connect(client, environ)
    except WorkerUnavailable:
        return None
    try:
        sock.settimeout(CONNECT_TIMEOUT_SECONDS)
        sock.sendall(b'{"v": 1, "kind": "ping"}\n')
        kind, payload = _read_frame(sock)
        return json.loads(payload) if kind == b"r" else None
    except (OSError, EOFError, ValueError):
        return None
    finally:
        sock.close()


# Worker side -------------------------------------------------------------

def _fingerprint(client: str) -> float:
    """Newest modification time among engine code, the hub manifest, and
    the client's top-level config. Any change recycles the worker."""
    newest = 0.0
    for top in ("shared", "tools", "synthesizers"):
        stack: List[str] = [str(JEMS_ROOT / top)]
        while stack:
            try:
                entries = list(os.scandir(stack.pop()))
            except OSError:
                continue
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in ("__pycache__", "node_modules", ".git"):
                        stack.append(entry.path)
                elif entry.name.endswith((".py", ".json")):
                    newest = max(newest, entry.stat().st_mtime)
    paths = [JEMS_ROOT / "requests" / "manifest.json"]
    client_dir = Path(os.environ.get("JEMS_CLIENTS_ROOT", "")) / client
    try:
        paths += [Path(entry.path) for entry in os.scandir(client_dir) if entry.name.endswith(".json")]
    except OSError:
        pass
    for path in paths:
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            pass
    return newest


def _readline(sock: socket.socket) -> bytes:
    """The routing line, a byte at a time, so nothing after it (the
    request itself, and any passed descriptors) is read here."""
    out = bytearray()
    while len(out) < MAX_ROUTING_LINE:
        byte = sock.recv(1)
        if not byte or byte == b"\n":
            return bytes(out)
        out += byte
    raise ValueError("routing line too long")


def _handler_tool(script: str) -> Optional[str]:
    path = Path(script)
    if path.name != "request_handler.py" or path.parent.parent not in (JEMS_ROOT / "tools", JEMS_ROOT / "synthesizers"):
        return None
    return path.parent.name


def _new_std(fd: int, mode: str, encoding: str) -> io.TextIOWrapper:
    """A text stream on fd 0, 1, or 2 (a pipe or a socket), as the
    interpreter makes at start-up: buffered, not closing the descriptor."""
    if mode == "r":
        return io.TextIOWrapper(io.BufferedReader(io.FileIO(fd, "r", closefd=False)), encoding=encoding,
                                errors="strict")
    return io.TextIOWrapper(io.BufferedWriter(io.FileIO(fd, "w", closefd=False)), encoding=encoding,
                            errors="backslashreplace")


def _run_request(script: str, cwd: str, env: Dict[str, str], argv: List[str], base_path: List[str]) -> int:
    """Run one script as `python script argv...` would, in this (forked)
    process, with fds 0 to 2 already in place. Returns the exit code."""
    import atexit
    import runpy
    import threading
    import traceback
    os.environ.clear()
    os.environ.update(env)
    os.chdir(cwd)
    encoding = env.get("PYTHONIOENCODING", "").split(":")[0] or "utf-8"
    sys.stdin, sys.stdout, sys.stderr = _new_std(0, "r", encoding), _new_std(1, "w", encoding), _new_std(2, "w", encoding)
    sys.__stdin__, sys.__stdout__, sys.__stderr__ = sys.stdin, sys.stdout, sys.stderr
    sys.argv = [script] + list(argv)
    sys.path[:] = [str(Path(script).parent)] + [p for p in base_path if p != str(JEMS_ROOT)]
    code = 0
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as stop:
        if stop.code is None:
            code = 0
        elif isinstance(stop.code, int):
            code = stop.code
        else:
            print(stop.code, file=sys.stderr)
            code = 1
    except BaseException:  # noqa: BLE001 - as the interpreter would: print and exit 1
        traceback.print_exc()
        code = 1
    for thread in threading.enumerate():
        if thread is not threading.main_thread() and not thread.daemon:
            thread.join()
    try:
        atexit._run_exitfuncs()
    except BaseException:  # noqa: BLE001
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    return code & 0xFF


class Zygote:
    def __init__(self, client: str, listener: socket.socket, preload_tools: bool):
        self.client = client
        self.listener = listener
        self.preload_tools = preload_tools
        self.base_path = list(sys.path)
        self.served = 0
        self.started = time.time()
        self.max_requests = int(os.environ.get(MAX_REQUESTS_ENV) or DEFAULT_MAX_REQUESTS)
        self.idle_seconds = float(os.environ.get(IDLE_ENV) or DEFAULT_IDLE_SECONDS)
        self.check_every = float(os.environ.get(CHECK_ENV) or FINGERPRINT_EVERY_SECONDS)
        self.fingerprint = _fingerprint(client)
        self.checked = time.monotonic()
        self.tool_zygotes: Dict[str, socket.socket] = {}

    # The routing decision: never the request's content.
    def stale(self) -> bool:
        now = time.monotonic()
        if now - self.checked < self.check_every:
            return False
        self.checked = now
        return _fingerprint(self.client) != self.fingerprint

    def serve_forever(self) -> None:
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)  # reap connection processes
        self.listener.settimeout(self.idle_seconds)
        while self.served < self.max_requests:
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                break  # idle: free the memory
            except InterruptedError:
                continue
            try:
                if not _peer_is_us(conn):
                    conn.close()
                    continue
                conn.settimeout(5)
                route = json.loads(_readline(conn) or b"{}")
                conn.settimeout(None)
            except (OSError, ValueError):
                conn.close()
                continue
            kind = route.get("kind")
            if kind == "ping":
                self._reply(conn, {"ok": True, "pid": os.getpid(), "client": self.client, "served": self.served,
                                   "uptime": round(time.time() - self.started, 1),
                                   "preloaded_tools": sorted(self.tool_zygotes)})
                continue
            if kind not in ("fds", "framed") or not isinstance(route.get("script"), str):
                self._reply(conn, {"error": "bad request"})
                continue
            if self.stale():
                self._reply(conn, {"error": "recycling"})
                break
            self.served += 1
            tool = _handler_tool(route["script"]) if self.preload_tools else None
            if tool in PRELOAD_TOOLS and self._hand_to_tool(tool, route["script"], conn, kind):
                continue
            self._fork_for(conn, kind, route["script"])
        self.shutdown()

    def _reply(self, conn: socket.socket, value: dict) -> None:
        try:
            conn.sendall(_frame(b"r" if "error" not in value else b"x", json.dumps(value).encode("utf-8")))
        except OSError:
            pass
        conn.close()

    def _fork_for(self, conn: socket.socket, kind: str, script: str) -> None:
        pid = os.fork()
        if pid == 0:
            try:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                self.listener.close()
                for side in self.tool_zygotes.values():
                    side.close()
                code = _serve_connection(conn, kind, script, self.client, self.base_path)
            except BaseException:  # noqa: BLE001 - a connection process never returns to the loop
                code = 70
            os._exit(code)
        conn.close()

    def _hand_to_tool(self, tool: str, script: str, conn: socket.socket, kind: str) -> bool:
        side = self.tool_zygotes.get(tool)
        if side is None:
            side = self._start_tool_zygote(tool, script)
            if side is None:
                return False
            self.tool_zygotes[tool] = side
        try:
            socket.send_fds(side, [json.dumps({"kind": kind, "script": script}).encode("utf-8") + b"\n"],
                            [conn.fileno()])
        except OSError:
            self.tool_zygotes.pop(tool, None)
            side.close()
            return False
        conn.close()
        return True

    def _start_tool_zygote(self, tool: str, script: str) -> Optional[socket.socket]:
        """A warm process for one tool: its handler module and the tool's
        own modules imported once (not run). It forks a connection process
        for each request handed to it."""
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        pid = os.fork()
        if pid:
            theirs.close()
            return ours
        ours.close()
        self.listener.close()
        for side in self.tool_zygotes.values():
            side.close()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        code = 0
        try:
            import runpy
            sys.path.insert(0, str(Path(script).parent))
            cwd = os.getcwd()
            os.chdir(str(Path(script).parent))
            try:
                runpy.run_path(script, run_name="__jems_preload__")
            except BaseException:  # noqa: BLE001 - a module that will not load is loaded per request instead
                pass
            os.chdir(cwd)
            del sys.path[0]
            buffer = b""
            while True:
                data, fds, _flags, _addr = socket.recv_fds(theirs, 4096, 1)
                if not data:
                    break
                buffer += data
                if not fds:
                    continue
                route = json.loads(buffer.split(b"\n", 1)[0])
                buffer = b""
                conn = socket.socket(fileno=fds[0])
                child = os.fork()
                if child == 0:
                    theirs.close()
                    try:
                        code = _serve_connection(conn, route["kind"], route["script"], self.client, self.base_path)
                    except BaseException:  # noqa: BLE001
                        code = 70
                    os._exit(code)
                conn.close()
        except BaseException:  # noqa: BLE001
            code = 1
        os._exit(code)

    def shutdown(self) -> None:
        try:
            self.listener.close()
        except OSError:
            pass
        for side in self.tool_zygotes.values():
            side.close()  # each tool process sees EOF and exits
        try:
            if socket_path(self.client).exists():
                os.unlink(socket_path(self.client))
        except OSError:
            pass


def _serve_connection(conn: socket.socket, kind: str, script: str, client: str, base_path: List[str]) -> int:
    """In the forked connection process: read the request, run it in one
    more fork (so its exit code can be reported), and relay."""
    _default_signals()
    conn.settimeout(REQUEST_READ_TIMEOUT_SECONDS)  # a caller that never sends is dropped
    if kind == "fds":
        data, fds, _flags, _addr = socket.recv_fds(conn, 65536, 3)
        if len(fds) != 3 or len(data) < 4:
            return 2
        size = struct.unpack(">I", data[:4])[0]
        body = data[4:]
        if size > MAX_HEADER:
            return 2
        while len(body) < size:
            body += _recv_exact(conn, size - len(body))
        request = json.loads(body)
        stdin_fd, stdout_fd, stderr_fd = fds
        relay = None
    else:
        size = struct.unpack(">I", _recv_exact(conn, 4))[0]
        if size > MAX_HEADER:
            return 2
        request = json.loads(_recv_exact(conn, size))
        stdin_data = _recv_exact(conn, int(request.get("stdin_length") or 0))
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        stdin_fd, stdout_fd, stderr_fd = in_r, out_w, err_w
        relay = (in_w, out_r, err_r, stdin_data)
    conn.settimeout(None)
    env = {str(k): str(v) for k, v in (request.get("env") or {}).items()}
    env[CLIENT_ENV] = client
    cwd = str(request.get("cwd") or Path(script).parent)
    argv = [str(a) for a in request.get("argv") or []]

    pid = os.fork()
    if pid == 0:
        os.dup2(stdin_fd, 0)
        os.dup2(stdout_fd, 1)
        os.dup2(stderr_fd, 2)
        os.closerange(3, 4096)
        _default_signals()
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        try:
            code = _run_request(script, cwd, env, argv, base_path)
        except BaseException:  # noqa: BLE001
            code = 1
        os._exit(code)
    for fd in (stdin_fd, stdout_fd, stderr_fd):
        os.close(fd)
    conn.sendall(_frame(b"p", json.dumps({"pid": pid}).encode("utf-8")))
    status = _relay(conn, pid, relay) if relay else _watch(conn, pid)
    code = os.waitstatus_to_exitcode(status) if status is not None else -9
    try:
        conn.sendall(_frame(b"x", json.dumps({"exit": code}).encode("utf-8")))
    except OSError:
        pass
    return 0


def _stop(pid: int) -> int:
    """Stop the request: SIGTERM, a short grace (an #ai handler logs its
    usage), then SIGKILL."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return status
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return os.waitpid(pid, 0)[1]


def _watch(conn: socket.socket, pid: int) -> int:
    """`fds` mode: wait for the process; if the caller goes away, stop it.
    A pidfd (Linux) wakes this the moment the process ends; elsewhere a
    short poll."""
    pidfd = None
    if hasattr(os, "pidfd_open"):
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            pidfd = None
    try:
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status
            ready, _, _ = select.select([conn] + ([pidfd] if pidfd is not None else []), [], [],
                                        1.0 if pidfd is not None else 0.01)
            if conn in ready:
                try:
                    gone = conn.recv(1, socket.MSG_PEEK) == b""
                except OSError:
                    gone = True
                if gone:
                    return _stop(pid)
    finally:
        if pidfd is not None:
            os.close(pidfd)


def _relay(conn: socket.socket, pid: int, relay) -> int:
    """`framed` mode: feed stdin, send stdout and stderr as they come, and
    stop the process if the caller closes the connection."""
    in_w, out_r, err_r, stdin_data = relay
    pending = memoryview(stdin_data)
    writing = [in_w] if pending else []
    if not pending:
        os.close(in_w)
    open_fds = {out_r: b"o", err_r: b"e"}
    while open_fds:
        ready, can_write, _ = select.select(list(open_fds) + [conn], writing, [], 0.5)
        if can_write:
            try:
                pending = pending[os.write(in_w, pending[:65536]):]
            except OSError:
                pending = memoryview(b"")
            if not pending:
                os.close(in_w)
                writing = []
        if conn in ready:
            try:
                gone = conn.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                gone = True
            if gone:
                for fd in list(open_fds) + writing:
                    os.close(fd)
                return _stop(pid)
        for fd in [fd for fd in ready if fd in open_fds]:
            chunk = os.read(fd, 65536)
            if not chunk:
                os.close(fd)
                del open_fds[fd]
                continue
            try:
                conn.sendall(_frame(open_fds[fd], chunk))
            except OSError:
                for other in list(open_fds) + writing:
                    os.close(other)
                return _stop(pid)
    for fd in writing:
        os.close(fd)
    return _watch(conn, pid)  # its output is done; still stop it if the caller leaves


def _on_term(_signum, _frame) -> None:
    raise SystemExit(0)


def _default_signals() -> None:
    """A forked process does not keep the zygote's signal handling."""
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)


def _allowed_name(name: str) -> bool:
    return name in _ZYGOTE_ENV_KEEP or name.startswith("LC_")


def _scrubbed_environment() -> Dict[str, str]:
    return {name: value for name, value in os.environ.items() if _allowed_name(name)}


def _preload() -> None:
    import importlib
    if str(JEMS_ROOT) not in sys.path:
        sys.path.append(str(JEMS_ROOT))
    for name in PRELOAD_MODULES:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - a missing optional library is imported (or not) per request
            pass
    try:
        # The hub manifest, validated once here (engine code, no request
        # data): every request's broker reads it again and only checks that
        # its bytes are the same (request_registry._VALIDATED).
        from shared.broker import request_registry
        request_registry.shared_registry()
    except Exception:  # noqa: BLE001 - a manifest that will not load is read (and reported) per request
        pass
    _cache_compiled_scripts()


# Each script compiled once in the worker, not on every request: runpy
# compiles a script's source each time it runs it, which for a tool's
# request handler costs about as much as the request's own routing. Keyed
# on the file's path and its exact bytes (read again on every run), so a
# changed file is compiled again (the worker also recycles on any engine
# change). Only the zygotes fill it (a tool's zygote when it preloads the
# tool's handler); a request's own process adds nothing that outlives it.
_COMPILED: Dict[tuple, object] = {}


def _cache_compiled_scripts() -> None:
    import io
    import runpy
    original = getattr(runpy, "_get_code_from_file", None)
    if original is None or getattr(original, "_jems_cached", False):
        return

    def cached(*args):
        # runpy's own steps for a source file (Python 3.11 also passes the
        # run name, which it does not use): read the file through
        # io.open_code and compile its bytes. Anything else runs as before.
        fname = args[-1] if args else None
        if not isinstance(fname, str) or not fname.endswith(".py"):
            return original(*args)
        try:
            with io.open_code(os.path.abspath(fname)) as f:
                source = f.read()
        except OSError:
            return original(*args)
        key = (fname, os.path.abspath(fname), source)
        code = _COMPILED.get(key)
        if code is None:
            code = compile(source, fname, "exec")
            _COMPILED[key] = code
        return code, fname

    cached._jems_cached = True
    runpy._get_code_from_file = cached


def unsafe_dir(directory: Path) -> Optional[str]:
    """Why the socket directory may not be used, or None: it must belong to
    this user and be open to no one else (0700). The check itself never
    changes; this only puts it in words."""
    try:
        info = directory.stat()
    except OSError as error:
        return f"its socket folder {directory} cannot be read ({error.strerror or error})"
    if info.st_uid != os.getuid():
        return f"its socket folder {directory} belongs to another user (uid {info.st_uid}, not {os.getuid()})"
    if info.st_mode & 0o077:
        return (f"its socket folder {directory} is open to other users (mode {info.st_mode & 0o777:o}); "
                f"run chmod 700 on it, or set {DIR_ENV} to a folder only this user can open")
    return None


def _say_refused(client: str, problem: str) -> None:
    """One line on stderr (the webapp logs it) when the worker will not start."""
    try:
        print(f"jems hub worker for {client} not started: {problem}. Requests run as subprocesses until it is fixed.",
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def start(client: str) -> int:
    """Start the client's worker unless one is running, detached, and
    return at once. The worker is a fresh interpreter started with only the
    allowlisted environment, so no secret of the caller's is ever in its
    memory, not even in the process's initial environment block."""
    if not valid_client(client) or not enabled():
        return 2
    if ping(client) is not None:
        return 0
    # The detached worker's stderr goes nowhere, so say here why it would refuse.
    problem = unsafe_dir(run_dir()) if run_dir().exists() else None
    if problem:
        _say_refused(client, problem)
        return 3
    first = os.fork()
    if first:
        os.waitpid(first, 0)
        return 0
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        os.closerange(3, 4096)
        os.execve(sys.executable, [sys.executable, str(Path(__file__).resolve()), "serve", "--client", client],
                  _scrubbed_environment())
    finally:
        os._exit(1)


def serve(client: str) -> int:
    """Run the client's worker in this process until it recycles."""
    if not valid_client(client) or not enabled():
        return 2
    if any(not _allowed_name(name) for name in os.environ):
        # Never hold the caller's environment: start again with the allowlist only.
        os.execve(sys.executable, [sys.executable, str(Path(__file__).resolve()), "serve", "--client", client],
                  _scrubbed_environment())
    directory = run_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    problem = unsafe_dir(directory)
    if problem:
        _say_refused(client, problem)
        return 3  # someone else's directory, or open to others: refuse
    import fcntl
    lock = open(directory / f"{client}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 4  # another worker for this client is starting or running
    path = socket_path(client)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    _preload()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)
    try:
        listener.bind(str(path))
    finally:
        os.umask(old_umask)
    listener.listen(64)
    (directory / f"{client}.pid").write_text(str(os.getpid()), encoding="ascii")
    zygote = Zygote(client, listener, preload_tools=os.environ.get(PRELOAD_ENV, "tools") != "none")
    signal.signal(signal.SIGTERM, _on_term)
    try:
        zygote.serve_forever()
    finally:
        zygote.shutdown()
        lock.close()
    return 0


def stop(client: str) -> bool:
    """Stop the client's worker (in-flight requests finish)."""
    try:
        pid = int((run_dir() / f"{client}.pid").read_text(encoding="ascii"))
        os.kill(pid, signal.SIGTERM)
        return True
    except (OSError, ValueError):
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The persistent #hub worker for one client.")
    parser.add_argument("action", choices=("start", "status", "stop", "serve"))
    parser.add_argument("--client", required=True)
    args = parser.parse_args(argv)
    if args.action == "start":
        return start(args.client)
    if args.action == "serve":
        return serve(args.client)
    if args.action == "stop":
        return 0 if stop(args.client) else 1
    status = ping(args.client)
    print(json.dumps(status or {"ok": False, "enabled": enabled()}))
    return 0 if status else 1


if __name__ == "__main__":
    if str(JEMS_ROOT) not in sys.path:
        sys.path.insert(0, str(JEMS_ROOT))
    raise SystemExit(main())
