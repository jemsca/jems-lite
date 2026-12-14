
from __future__ import annotations
import os

import json
from pathlib import Path
from typing import List, Optional

ACTIONS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
) / "actions"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))

_REQUIRED_KEYS = ("tool", "actions")


class ActionError(Exception):
    """An action MANIFEST problem (malformed, missing required keys) -
    never raised for "this tool has vetted nothing" (that's the normal,
    current state for every tool - see this module's own docstring), and
    never anything about an action's own real execution (that's the
    acting tool's own CLI's job to raise)."""


def load_action_registry(tool: str) -> dict:
    """{"tool": ..., "actions": [...]} - an empty `actions` list (not an
    error) when this tool has no `actions/<tool>/manifest.json` at all,
    since "vetted nothing yet" is the real, current, expected state for
    every tool today."""
    manifest_path = ACTIONS_ROOT / tool / "manifest.json"
    if not manifest_path.exists():
        return {"tool": tool, "actions": []}
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    missing = [k for k in _REQUIRED_KEYS if k not in manifest]
    if missing:
        raise ActionError(f"{tool!r}'s action manifest is missing required key(s): {missing}")
    return manifest


def find_action(tool: str, name: str) -> Optional[dict]:
    """The named action's own manifest entry, or None if this tool hasn't
    vetted an action by that name (not an error - see this module's own
    docstring on why "nothing registered" is never raised)."""
    registry = load_action_registry(tool)
    return next((a for a in registry["actions"] if a["name"] == name), None)


def is_allowlisted(client: str, tool: str, action_name: str) -> bool:
    """Whether THIS CLIENT's own jems.json explicitly allows this action
    for this tool - absence of the client's jems.json, the tool's own
    entry, or the specific name all mean False, never an error (matches
    connectors' own "no instance config = unavailable" convention)."""
    jems_json_path = CLIENTS_ROOT / client / "jems.json"
    if not jems_json_path.exists():
        return False
    with open(jems_json_path, encoding="utf-8") as f:
        jems_cfg = json.load(f)
    vetted = jems_cfg.get("tools", {}).get(tool, {}).get("vetted_actions", [])
    return action_name in vetted


def is_ready_to_invoke(client: str, tool: str, action_name: str) -> bool:
    """Both of this module's own two gates at once - the acting tool has
    vetted the action AND this client's own config allows it. Still not
    the whole picture: the caller's own third gate (the specific step is
    really colored orange with a real tag) is checked separately, before
    this is ever called."""
    return find_action(tool, action_name) is not None and is_allowlisted(client, tool, action_name)
