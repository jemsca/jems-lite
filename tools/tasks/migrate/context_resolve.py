
from __future__ import annotations
import os

import json
import re
import sys
from pathlib import Path
from typing import Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))
sys.path.insert(0, str(REPO_ROOT))
_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))

from shared.config import connector_loader  # noqa: E402

PROVIDERS_ROOT = REPO_ROOT / "providers"


def _load_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def side_config(client: str, context: str) -> Tuple[dict, dict, dict]:
    tasks_config = _load_json(CLIENTS_ROOT / client / "tasks.json")
    jems_config = _load_json(CLIENTS_ROOT / client / "jems.json")
    contexts = tasks_config.get("contexts", {})
    if context not in contexts:
        raise SystemExit(f"ERROR: no context {context!r} in {client}'s tasks.json. Known: {list(contexts)}")
    instances = jems_config.get("tools", {}).get("tasks", {}).get("instances", {})
    if context not in instances:
        raise SystemExit(f"ERROR: no tasks instance {context!r} in {client}'s jems.json. Known: {list(instances)}")
    return contexts[context], instances[context], jems_config


def verify_expected_title(provider, doc_ref: str, client: str, context: str, expected_title: str) -> None:
    """Refuse to resolve a context if its configured document reference
    points at a different live document."""
    list_files = getattr(provider, "list_files", None)
    if list_files is None:
        raise SystemExit(
            f"ERROR: {client}/{context}'s expected_title check requires a provider "
            "that supports list_files(); this one does not."
        )
    listing = list_files()
    files = listing.get("files", []) if isinstance(listing, dict) else listing
    entry = next((item for item in files if item.get("id") == doc_ref), None)
    actual_title = entry.get("title") if entry else None
    if actual_title != expected_title:
        raise SystemExit(
            f"ERROR: {client}/{context} resolved to a document titled {actual_title!r}, "
            f"not the expected {expected_title!r} - refusing to read or write. Check "
            "which client's secrets are active in this process before retrying."
        )


def _resolve_local_doc_ref(provider_cls, doc_ref, instance_config: dict):
    """Same rule as cli.resolve_local_doc_ref (kept separate so migrate/
    does not import cli.py): a relative markdown file_path without a
    files_instance is read against the clients root."""
    if not getattr(provider_cls, "doc_ref_is_local_path", False):
        return doc_ref
    if instance_config.get("files_instance") is not None or not isinstance(doc_ref, str) or not doc_ref:
        return doc_ref
    if Path(doc_ref).is_absolute() or re.match(r"^[A-Za-z]:[\\/]", doc_ref):
        return doc_ref
    return str(CLIENTS_ROOT / doc_ref)


def connector_for(client: str, context: str):
    """(provider, provider_cls, doc_ref, color_codes, connector_name,
    buckets) - buckets come from tasks.json (the declared shape), not from
    reading the live document, so this works even before a target file
    exists yet."""
    context_config, instance_config, jems_config = side_config(client, context)
    connector_name = instance_config["connector"]
    try:
        provider, doc_ref = connector_loader.build_client(
            connector_name,
            instance_config,
            PROVIDERS_ROOT,
            auth_profiles=jems_config.get("auth_profiles"),
        )
        provider_cls, _ = connector_loader.load_connector(connector_name, PROVIDERS_ROOT)
    except connector_loader.ConnectorError as e:
        raise SystemExit(f"ERROR: {e}")
    expected_title = instance_config.get("expected_title")
    if expected_title is not None:
        verify_expected_title(provider, doc_ref, client, context, expected_title)
    doc_ref = _resolve_local_doc_ref(provider_cls, doc_ref, instance_config)
    color_codes = connector_loader.load_connector_colors(connector_name, PROVIDERS_ROOT)
    return provider, provider_cls, doc_ref, color_codes, connector_name, context_config.get("buckets", [])
