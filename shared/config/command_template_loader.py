
from __future__ import annotations
import os

import json
from pathlib import Path
from typing import Optional

ACTIONS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
) / "actions"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))

_REQUIRED_KEYS = ("tool", "command_templates")


class CommandTemplateError(Exception):
    """A command-template MANIFEST problem (malformed, missing required
    keys) - never raised for "this tool has published no templates" (the
    normal, current state for every tool - see this module's own
    docstring)."""


def load_command_template_registry(tool: str) -> dict:
    """{"tool": ..., "command_templates": [...]} - an empty
    `command_templates` list (not an error) when this tool has no
    `actions/<tool>/manifest.json` at all, or has one with no
    `command_templates` key (a tool that only publishes `actions` and no
    command templates, or vice versa, is normal - the two keys are
    independent, see this module's own docstring)."""
    manifest_path = ACTIONS_ROOT / tool / "manifest.json"
    if not manifest_path.exists():
        return {"tool": tool, "command_templates": []}
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    if "tool" not in manifest:
        raise CommandTemplateError(f"{tool!r}'s action manifest is missing required key(s): ['tool']")
    return {"tool": manifest["tool"], "command_templates": manifest.get("command_templates", [])}


def find_command_template(tool: str, name: str) -> Optional[dict]:
    """The named command template's own manifest entry
    (`{"name", "templates": {"<platform>": "<template string>"}}`), or
    None if this tool hasn't published one by that name (not an error -
    same posture as `action_loader.find_action()`)."""
    registry = load_command_template_registry(tool)
    return next((t for t in registry["command_templates"] if t["name"] == name), None)


def render_command_template(tool: str, name: str, platform: str, flags: dict) -> Optional[str]:
    """The rendered command STRING for this tool/name/platform, with
    `flags` substituted into the template's own `{flag}` placeholders via
    `str.format(**flags)`, or None if no template is published for this
    tool/name, or none of its platforms match. Never runs anything -
    rendering is the whole job; `run-auto`'s existing "command" kind runs
    whatever ends up in a step's note, unchanged."""
    template = find_command_template(tool, name)
    if template is None:
        return None
    platform_template = template.get("templates", {}).get(platform)
    if platform_template is None:
        return None
    return platform_template.format(**flags)
