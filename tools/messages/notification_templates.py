"""Loads and renders a client's own named notification templates - email subject/body with {{merge_tag}} placeholders, configured per client in messages.json's own notification_templates block."""

from __future__ import annotations
import os

import json
import re
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))
_TOKEN_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")


class NotificationTemplateError(Exception):
    """A notification-template config or rendering problem."""


def load_notification_templates(client: str, clients_root: Optional[Path] = None) -> Dict[str, dict]:
    """{} (not an error) when this client has no messages.json, or one
    with no notification_templates block at all - the normal state for a
    client that only ever sends through a Gravity Forms notification
    object and has never needed this path."""
    root = clients_root or CLIENTS_ROOT
    path = root / client / "messages.json"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    templates = config.get("notification_templates", {})
    if not isinstance(templates, dict):
        raise NotificationTemplateError(f"{client!r}'s notification_templates must be an object.")
    return templates


def render_notification(
    client: str, notification_type: str, merge_values: Mapping[str, object],
    *, clients_root: Optional[Path] = None,
) -> Tuple[str, str]:
    """(subject, body) for `notification_type`, rendered from this
    client's own configured template. Raises NotificationTemplateError if
    no such template is configured, or a placeholder has no matching
    merge value - never silently sends a message with an unrendered
    {{token}} still in it."""
    templates = load_notification_templates(client, clients_root)
    template = templates.get(notification_type)
    if not isinstance(template, dict):
        raise NotificationTemplateError(
            f"no notification template {notification_type!r} configured for client {client!r}.")
    subject = _render(template.get("subject", ""), merge_values)
    body = _render(template.get("body", ""), merge_values)
    return subject, body


def _render(text: str, values: Mapping[str, object]) -> str:
    if not isinstance(text, str):
        raise NotificationTemplateError("a notification template's subject/body must be a string.")

    def replace(match: "re.Match[str]") -> str:
        key = match.group(1)
        if key not in values:
            raise NotificationTemplateError(f"missing template value {key!r}.")
        value = values[key]
        if value is None or isinstance(value, (dict, list, tuple, set)):
            raise NotificationTemplateError(f"template value {key!r} must be a scalar.")
        return str(value)

    rendered = _TOKEN_RE.sub(replace, text)
    if "{{" in rendered or "}}" in rendered:
        raise NotificationTemplateError("unrendered template syntax remains after rendering.")
    return rendered
