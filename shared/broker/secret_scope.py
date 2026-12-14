"""Per-handler secret scoping for #hub."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable, Mapping, Optional

from shared.broker import request_registry
from shared.config.connector_loader import namespaced_env_names
from shared.config.secrets_manifest import required_secrets

MODE_ENV = "JEMS_SECRET_SCOPE"
LOG_ENV = "JEMS_SECRET_SCOPE_LOG"
MODES = ("off", "log", "strip", "enforce")
DEFAULT_MODE = "log"
# A caller that must never pass more than a handler is granted, whatever
# JEMS_SECRET_SCOPE says: the webapp holds host secrets (the tenant-store key)
# and every client's sign-in app secrets in one environment.
CALLER_MINIMUM = {"webapp": "strip"}
# The same minimum keyed on the process's entry point rather than the caller
# name a request carries: a webapp script that runs another tool's hub client
# sends that tool's caller name, but its environment is still the webapp's.
ENTRY_MINIMUM = {"webapp": "strip"}
# The webapp's entry point: the folder of the scripts its pages run, as a
# subprocess or in the #hub worker (both set sys.argv[0] to the script).
WEBAPP_ENTRY_DIR = ("tools", "webapp", "py")
_STRENGTH = {mode: rank for rank, mode in enumerate(MODES)}

# Host-level secrets the webapp holds for itself; no handler needs them.
HOST_SECRET_NAMES = frozenset({"JEMS_WEBAPP_SECRET_KEY", "GOOGLE_CLIENT_SECRET_WEBAPP"})
_SECRET_PREFIXES = ("BW_SESSION", "BWS_ACCESS_TOKEN", "BW_CLIENTSECRET", "BW_CLIENT_SECRET",
                    "BW_PASSWORD", "BW_MASTER_PASSWORD", "JEMSC_")
_SENSITIVE_RE = re.compile(
    r"(?:token|secret|password|passwd|credential|session|auth|api[_-]?key|private[_-]?key|"
    r"(?:folder|calendar)[_-]?id)",
    re.I,
)
_SYSTEM_NAMES = frozenset(name.upper() for name in (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "USERNAME", "USER", "LOGNAME", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "OS", "LANG", "LANGUAGE", "TZ", "TERM", "SHELL", "PWD", "VIRTUAL_ENV",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "PLAYWRIGHT_BROWSERS_PATH",
))
_SYSTEM_PREFIXES = ("LC_", "PYTHON", "XDG_")
# Settings the broker or audit capture set for the child; always passed.
_BROKER_NAMES = frozenset({"JEMS_REQUEST_TARGET_INSTANCE", "JEMS_ACTIVE_CLIENT", "JEMS_CLIENT",
                           "JEMS_CLIENTS_ROOT", MODE_ENV, LOG_ENV})


def mode(minimum: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> str:
    """The active mode: `JEMS_SECRET_SCOPE`, raised to `minimum` when given
    (a caller such as the webapp may require at least `strip`). An unknown
    value counts as the default."""
    value = (environ if environ is not None else os.environ).get(MODE_ENV, "").strip().lower()
    current = value if value in _STRENGTH else DEFAULT_MODE
    if minimum in _STRENGTH and _STRENGTH[minimum] > _STRENGTH[current]:
        return minimum
    return current


def stricter(*modes: Optional[str]) -> Optional[str]:
    """The strictest of `modes`; unknown values and None are ignored."""
    known = [m for m in modes if m in _STRENGTH]
    return max(known, key=_STRENGTH.__getitem__) if known else None


def entry_point(argv0: Optional[str] = None) -> Optional[str]:
    """`webapp` when this process was started as one of the webapp's scripts
    (`tools/webapp/py/<script>.py`, from `sys.argv[0]` unless `argv0` is
    given), else None. Read from the process, never from a request, so a
    request cannot claim or shed it."""
    script = (sys.argv[0] if getattr(sys, "argv", None) else "") if argv0 is None else argv0
    if not script:
        return None
    try:
        folder = Path(script).resolve().parent.parts
    except (OSError, RuntimeError, ValueError):
        return None
    return "webapp" if tuple(part.lower() for part in folder[-3:]) == WEBAPP_ENTRY_DIR else None


def caller_minimum(caller: Optional[str], argv0: Optional[str] = None) -> Optional[str]:
    """A request's minimum mode: the stricter of its caller name's
    (`CALLER_MINIMUM`) and its entry point's (`ENTRY_MINIMUM`), so a webapp
    script is at least `strip` whatever caller name it sends."""
    own = CALLER_MINIMUM.get(caller) if isinstance(caller, str) else None
    return stricter(own, ENTRY_MINIMUM.get(entry_point(argv0)))


# What known_secret_names() and granted_names() found, kept for the life of
# this process beside the exact contents of the client files they read
# (each folder of the clients root with its `jems.json` and
# `.secrets-map.json`), so a broker that makes many calls does not work the
# same names out again from the same files. The files are read again on
# every call (cheap; parsing and walking them is not), so a change to any
# of them, or a client folder added or removed, is seen at once. Names
# only, never values. The engine's own connector manifests are code: a
# process uses the engine it started with, as for the rest of the engine.
_FOUND: dict = {}


def _contents(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _inputs(clients_root: Path) -> tuple:
    root = os.fspath(clients_root)
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return ()
    return tuple((entry, _contents(os.path.join(root, entry, "jems.json")),
                  _contents(os.path.join(root, entry, ".secrets-map.json"))) for entry in entries)


def _remembered(key: tuple, clients_root: Path, work) -> set:
    inputs = _inputs(clients_root)
    kept = _FOUND.get(key)
    if kept is not None and kept[0] == inputs:
        return set(kept[1])
    found = work()
    if _inputs(clients_root) == inputs:  # nothing changed while it was worked out
        _FOUND[key] = (inputs, frozenset(found))
    return found


def _client_dirs(clients_root: Path) -> list:
    try:
        return sorted(p for p in clients_root.iterdir()
                      if p.is_dir() and ((p / "jems.json").is_file() or (p / ".secrets-map.json").is_file()))
    except OSError:
        return []


def _read_json(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _names_for(client: str, tool: Optional[str], instance: Optional[str], clients_root: Path,
               config: Optional[dict] = None) -> set:
    return {entry["env"] for entry in required_secrets(client, tool, instance, clients_root=clients_root,
                                                       config=config)
            if isinstance(entry.get("env"), str) and entry["env"]}


def _route_targets(config: dict) -> list:
    """(caller, target_tool, target_instance) for every enabled client route."""
    found = []
    for route in (config.get("tool_requests") or {}).values():
        if not isinstance(route, dict) or route.get("enabled") is not True:
            continue
        instances = set()
        if isinstance(route.get("target_instance"), str):
            instances.add(route["target_instance"])
        if isinstance(route.get("target_routes"), dict):
            instances.update(v for v in route["target_routes"].values() if isinstance(v, str))
        for caller in route.get("allowed_callers") or []:
            for instance in instances:
                if isinstance(caller, str) and isinstance(route.get("target_tool"), str):
                    found.append((caller, route["target_tool"], instance))
    return found


def granted_names(client: str, tool: str, instance: Optional[str], clients_root: Path,
                  registry: Optional[dict] = None) -> set:
    """Secret names the target (and anything it may call through #hub) needs.
    Raises OSError or ValueError when the client's config can't be read."""
    if registry is None:
        try:
            registry = request_registry.shared_registry()
        except Exception:  # noqa: BLE001 - a missing or invalid manifest: use names as written
            registry = {}
    aliases = json.dumps(registry.get("aliases", {}), sort_keys=True, default=str)
    return _remembered(("granted", client, tool, instance, str(clients_root), aliases), clients_root,
                       lambda: _granted_names(client, tool, instance, clients_root, registry))


def _granted_names(client: str, tool: str, instance: Optional[str], clients_root: Path,
                   registry: Optional[dict] = None) -> set:
    if registry is None:
        try:
            registry = request_registry.shared_registry()
        except Exception:  # noqa: BLE001 - a missing or invalid manifest: use names as written
            registry = {}
    canonical: dict = {}

    def canon(name: str) -> str:
        if name not in canonical:
            try:
                canonical[name] = request_registry.canonical_tool(name, registry)
            except Exception:  # noqa: BLE001 - use the name as written
                canonical[name] = name
        return canonical[name]

    config = _read_json(clients_root / client / "jems.json")
    routes = _route_targets(config)
    memo: dict = {}
    parsed: list = []  # the client's jems.json as required_secrets reads it, read once

    def names(target_tool: str, target_instance: Optional[str]) -> set:
        key = (target_tool, target_instance)
        if key not in memo:
            if not parsed:
                # Read as required_secrets reads it (an unreadable file raises the same way).
                with open(clients_root / client / "jems.json", encoding="utf-8") as f:
                    parsed.append(json.load(f))
            memo[key] = _names_for(client, target_tool, target_instance, clients_root, parsed[0])
        return memo[key]

    granted = set(names(tool, instance))
    seen_tools = {canon(tool)}
    queue = [canon(tool)]
    while queue:
        caller = queue.pop()
        for route_caller, target_tool, target_instance in routes:
            if canon(route_caller) != caller:
                continue
            granted |= names(target_tool, target_instance)
            target = canon(target_tool)
            if target not in seen_tools:
                seen_tools.add(target)
                queue.append(target)
    return granted


def known_secret_names(clients_root: Path) -> set:
    """Every secret name a client in this root declares, with its namespaced
    copies, plus the host secrets."""
    return _remembered(("known", str(clients_root)), clients_root, lambda: _known_secret_names(clients_root))


def _known_secret_names(clients_root: Path) -> set:
    names = set(HOST_SECRET_NAMES)
    for client_dir in _client_dirs(clients_root):
        client = client_dir.name
        declared = set()
        for item in _read_json(client_dir / ".secrets-map.json").get("items") or []:
            if isinstance(item, dict) and isinstance(item.get("env"), str):
                declared.add(item["env"])
        if (client_dir / "jems.json").is_file():
            try:
                declared |= _names_for(client, None, None, clients_root)
            except Exception:  # noqa: BLE001 - one unreadable client must not hide the others' names
                pass
        names |= declared
        for other in _client_dirs(clients_root):
            for name in declared:
                names.update(namespaced_env_names(other.name, name))
    return names


def is_secret_like(name: str, known: set) -> bool:
    if name in _BROKER_NAMES:
        return False  # the broker's own settings (JEMS_SECRET_SCOPE_LOG reads as "secret")
    upper = name.upper()
    return (name in known or upper.startswith(_SECRET_PREFIXES) or bool(_SENSITIVE_RE.search(name)))


def _allowed(name: str, settings: set, known: set) -> bool:
    upper = name.upper()
    if upper in _SYSTEM_NAMES or upper.startswith(_SYSTEM_PREFIXES) or name in _BROKER_NAMES:
        return True
    if name in settings:
        return True
    return upper.startswith("JEMS_") and not is_secret_like(name, known)


def _with_namespaced(client: str, names: Iterable[str]) -> set:
    result = set()
    for name in names:
        result.add(name)
        result.update(namespaced_env_names(client, name))
    return result


def scoped_envs(base: Mapping[str, str], client: str, tool: str, instance: Optional[str],
                clients_root: Path, registry: Optional[dict] = None) -> dict:
    """The strip and enforce environments for one target, plus the facts the
    log records. Values are copied from `base`; only names are reported."""
    known = known_secret_names(clients_root)
    error = None
    try:
        granted = granted_names(client, tool, instance, clients_root, registry)
    except Exception as exc:  # noqa: BLE001 - fail closed below, report the type only
        granted, error = set(), type(exc).__name__
    granted_all = _with_namespaced(client, granted)
    settings = set(_read_json(clients_root / client / "env.json")) - known
    strip = {k: v for k, v in base.items() if k in granted_all or not is_secret_like(k, known)}
    enforce = {k: v for k, v in base.items()
               if k in granted_all or (_allowed(k, settings, known) and not is_secret_like(k, known))}
    old_secret = sorted(k for k in base if is_secret_like(k, known))
    return {
        "strip": strip,
        "enforce": enforce,
        "granted": sorted(granted),
        "error": error,
        "secret_names_old": old_secret,
        "secret_names_scoped": sorted(k for k in strip if is_secret_like(k, known)),
        "withheld_secret_names": sorted(k for k in old_secret if k not in strip),
        "withheld_other_names": sorted(k for k in strip if k not in enforce),
        "missing_granted": sorted(n for n in granted if not any(c in base for c in _with_namespaced(client, [n]))),
    }


def _log_path() -> Path:
    configured = os.environ.get(LOG_ENV, "").strip()
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "jems-secret-scope.jsonl"


def _write_log(record: dict) -> None:
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass  # logging must never change a request's outcome


def handler_env(base: Mapping[str, str], *, client: str, tool: str, instance: Optional[str],
                clients_root: Path, caller: Optional[str] = None, capability: Optional[str] = None,
                path: str = "broker", registry: Optional[dict] = None,
                minimum: Optional[str] = None) -> dict:
    """The environment to hand one target subprocess, per the active mode."""
    active = mode(minimum)
    if active == "off":
        return dict(base)
    facts = scoped_envs(base, client, tool, instance, clients_root, registry)
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": active, "path": path,
        "client": client, "caller": caller, "capability": capability, "tool": tool, "instance": instance,
        **{k: v for k, v in facts.items() if k not in ("strip", "enforce")},
    }
    _write_log(record)
    if active == "log":
        return dict(base)
    return dict(facts[active])
