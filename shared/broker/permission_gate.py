"""#hub's permission gate: defence in depth for writes (the #iam sweep).

Every capability in `requests/manifest.json` declares `requires`
(test_manifest_requires.py): the #iam permission keys of which the person
must hold one, or `"tool"` when the target tool checks the person itself,
or `"caller"` when no person is checked (reads, `tables.*` writes with
their per-instance callers, and a person's own PIN, answer, or device).
Only a list of keys is checked here. When the client turns
the gate on, #hub checks every call to such a capability before it
dispatches, whoever the caller is:

- **A person is acting** (the request's actor is a `human`, as the webapp
  sets for every page): #iam is asked whether that person holds one of the
  keys, once for all of them (`iam.check_permission` with `permissions`,
  which tries them in order and stops at the first held one).
- **An agent, service, or device acts for a person** (`actor` not human,
  `on_behalf_of` a human, as #aide does): #iam is asked about the person,
  with `principal_kind` the actor's kind, so a `human_only` key is never
  granted to it.
- **No person** (a scheduled sweep, a command line, a tool acting on its
  own): the caller runs as a declared **service identity**, with only the
  keys the client lists for it under `services`; a `human_only` key is
  never a service's.

Client config, `jems.json` `tools.hub.permission_gate`:

    {"mode": "enforce", "iam_instance": "<iam instance>",
     "services": {"<caller tool>": ["tasks.edit", ...]}}

`mode` is `log` (refusals go to stderr and the call goes ahead, for a
review cycle) or `enforce` (a refusal is `PERMISSION_DENIED`). Without the
block nothing is checked, as before.

Run the persistent hub worker (`JEMS_HUB_WORKER=on`, hub_worker.py)
wherever a client enforces: each gated call is one more #iam call, about
0.5 s as a subprocess and 0.15 s with the worker. Enforcing without it is
allowed, because it is slower, not less safe (and a host without fork,
such as Windows, cannot run the worker), but it is reported loudly: the
container's start-up check warns (tools/webapp/docker/entrypoint.py,
`enforcing_clients`), and #hub prints a warning the first time a process
enforces for a client (`worker_warning`). As everywhere in #hub, the actor is
attribution, not authentication: this guards against a caller trusted too
far (an agent, a sweep, a page with a missing check), not against code on
the host.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MODES = ("log", "enforce")
_KEYS = {"mode", "iam_instance", "services"}
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_PERMISSION_RE = re.compile(r"^[a-z][a-z_]*\.[a-z][a-z_]*$")
# Kept in step with tools/iam/permissions.py HUMAN_ONLY_PERMISSIONS by
# tools/iam/test_permission_registry.py.
HUMAN_ONLY = frozenset({
    "settings.manage", "identities.manage", "equipment.edit", "tasks.review", "plans.deploy", "reports.reconcile",
    "rollup.emulate", "audit.approve", "aide.act", "secrets.manage", "secrets.grant",
    "emergency.send", "alerts.acknowledge", "fieldapp.view_as", "iam.pin_reset",
    "payments.accept", "payments.refund", "equipment.relocate", "plans.approve_deploy",
    "people.manage",
})


class GateConfigError(ValueError):
    pass


_cache: Dict[str, tuple] = {}


def gate_settings(clients_root: Path, client: str) -> Optional[Dict[str, Any]]:
    """`tools.hub.permission_gate`, checked, cached until jems.json changes."""
    path = Path(clients_root) / client / "jems.json"
    try:
        stat = path.stat()
    except OSError:
        return None
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    block = ((config.get("tools") or {}).get("hub") or {}).get("permission_gate")
    settings = validate(block) if block is not None else None
    _cache[str(path)] = (stamp, settings)
    return settings


def validate(block: Any) -> Dict[str, Any]:
    if not isinstance(block, dict) or set(block) - _KEYS or "iam_instance" not in block:
        raise GateConfigError("tools.hub.permission_gate needs iam_instance, plus optional mode and services.")
    mode = block.get("mode", "log")
    if mode not in MODES:
        raise GateConfigError(f"tools.hub.permission_gate mode must be one of {MODES}.")
    if not isinstance(block["iam_instance"], str) or not _IDENTIFIER_RE.fullmatch(block["iam_instance"]):
        raise GateConfigError("tools.hub.permission_gate iam_instance must be an instance name.")
    services = block.get("services") or {}
    if not isinstance(services, dict):
        raise GateConfigError("tools.hub.permission_gate services must be an object.")
    for caller, keys in services.items():
        if (not _IDENTIFIER_RE.fullmatch(str(caller)) or not isinstance(keys, list)
                or not all(isinstance(k, str) and _PERMISSION_RE.fullmatch(k) for k in keys)):
            raise GateConfigError(f"tools.hub.permission_gate services[{caller!r}] must list permission keys.")
        if set(keys) & HUMAN_ONLY:
            raise GateConfigError(f"Service {caller!r} cannot hold a human-only permission "
                                  f"({', '.join(sorted(set(keys) & HUMAN_ONLY))}).")
    return {"mode": mode, "iam_instance": block["iam_instance"], "services": services}


def required(capability: Dict[str, Any]) -> List[str]:
    """The keys to check; none for `"tool"` (the target tool checks the
    person) or `"caller"` (no person check)."""
    requires = capability.get("requires")
    return list(requires) if isinstance(requires, list) else []


def decide(settings: Dict[str, Any], capability: Dict[str, Any], caller: str, ctx: Dict[str, Any],
           check: Callable[[str, List[str], str], Optional[str]]) -> Tuple[bool, str]:
    """(allowed, why). `check(email, permissions, principal_kind)` asks #iam
    once about all the keys and returns the one held, or None (also when
    #iam fails: any failure is a no)."""
    keys = required(capability)
    if not keys:
        return True, "no permission required"
    actor = ctx.get("actor") or {}
    on_behalf_of = ctx.get("on_behalf_of") or {}
    if actor.get("kind") == "human":
        person, kind = actor.get("id", ""), "human"
    elif on_behalf_of.get("kind") == "human":
        person, kind = on_behalf_of.get("id", ""), actor.get("kind") or "agent"
    else:
        granted = [k for k in keys if k in (settings["services"].get(caller) or []) and k not in HUMAN_ONLY]
        if granted:
            return True, f"service {caller} holds {granted[0]}"
        return False, (f"{capability['name']} needs one of {', '.join(keys)}, and {caller!r} acts for no person "
                       "and holds none of them as a service.")
    held = check(person, keys, kind)
    if held in keys:
        return True, f"{person} holds {held}"
    return False, f"{person} does not hold any of {', '.join(keys)}, which {capability['name']} needs."


def enforcing_clients(clients_root: Path) -> List[str]:
    """The clients under a root whose gate enforces (for start-up checks).
    A client whose config cannot be read is skipped; #hub refuses its calls
    itself."""
    out = []
    try:
        folders = sorted(p for p in Path(clients_root).iterdir() if p.is_dir() and not p.name.startswith((".", "_")))
    except OSError:
        return out
    for folder in folders:
        try:
            settings = gate_settings(Path(clients_root), folder.name)
        except (OSError, ValueError):
            continue
        if settings and settings["mode"] == "enforce":
            out.append(folder.name)
    return out


def worker_warning(clients: List[str]) -> str:
    return (f"#hub permission gate enforces on {', '.join(clients)} without the hub worker: every gated call "
            "waits for one more #iam subprocess (about 0.5 s). Set JEMS_HUB_WORKER=on "
            "(shared/broker/hub_worker.py).")
