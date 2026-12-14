
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def _clients_root() -> Path:
    return Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))


def instance_health(client: str, tool: str, instance: str, clients_root: Optional[Path] = None,
                    environ: Optional[Mapping[str, str]] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """{tool, instance, configured, provider, credentials: [{env, present}],
    missing, state, checked_at}. `state` is `ok`, `unconfigured`, or
    `missing_credentials`."""
    root = clients_root or _clients_root()
    env = os.environ if environ is None else environ
    try:
        config = json.loads((root / client / "jems.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    block = ((config.get("tools") or {}).get(tool) or {}) if isinstance(config.get("tools"), dict) else {}
    instances = block.get("instances") if isinstance(block, dict) and isinstance(block.get("instances"), dict) else {}
    settings = instances.get(instance) if isinstance(instances.get(instance), dict) else None
    names = []
    if settings is not None:
        from shared.config import secrets_manifest
        try:
            names = [entry["env"] for entry in secrets_manifest.required_secrets(client, tool, instance)]
        except (OSError, ValueError, KeyError):
            names = []
    credentials = [{"env": name, "present": bool(str(env.get(name, "")).strip())} for name in names]
    missing = [item["env"] for item in credentials if not item["present"]]
    state = "unconfigured" if settings is None else ("missing_credentials" if missing else "ok")
    provider = None
    if settings is not None:
        for key in ("provider", "connector", "type"):
            if isinstance(settings.get(key), str):
                provider = settings[key]
                break
    return {
        "tool": tool, "instance": instance, "configured": settings is not None, "provider": provider,
        "credentials": credentials, "missing": missing, "state": state,
        "checked_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
    }


def respond(request_id: Optional[str], request: dict, tool: str, instance: Optional[str],
            response: Callable[..., dict], reject: Callable[..., dict]) -> dict:
    """The `<tool>.health` answer in the handler's own envelope."""
    if request.get("input") not in ({}, None):
        return reject(request_id, "INVALID_INPUT", f"{tool}.health takes no input.")
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")
    return response(request_id, "succeeded", result=instance_health(request["client"], tool, instance))
