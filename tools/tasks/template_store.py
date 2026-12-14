"""template_store.py - JSON-based task templates: CRUD for a client's own saved template DEFINITIONS (`C:/clients/<client>/task_templates/<template_id>.json`), plus the adapter that turns one into the exact `{id, content, note, checked, checkbox, color, heading, children}` node shape `engine.py`'s own `copy_subtree()` already expects - so instantiating a JSON template into a real board reuses that function UNCHANGED, rather than a second copy engine (see `engine.py`'s own docstring, and `migrate/snapshot_import.py`'s `copy_tree()`, which already anticipated exactly this "a future non-context source" case)."""

from __future__ import annotations

import json
import os
import types
from pathlib import Path
from typing import Any, Dict, List, Tuple

CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))


def _templates_dir(client: str) -> Path:
    return CLIENTS_ROOT / client / "task_templates"


def load_template(client: str, template_id: str) -> dict:
    """The raw, authored JSON dict - `{"title", "note", "children": [...]}`,
    recursively. Raises `FileNotFoundError` (not a silent empty default -
    unlike a connector's "no instance config" convention, a template a
    caller explicitly asked for by id either exists or the caller made a
    mistake) if no such template is saved for this client."""
    path = _templates_dir(client) / f"{template_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"no template {template_id!r} saved for client {client!r} (looked in {path})")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_template(client: str, template_id: str, data: dict) -> None:
    """Writes (or overwrites) this client's own saved template - creates
    `task_templates/` under the client's own folder if it doesn't exist
    yet."""
    path = _templates_dir(client) / f"{template_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def list_templates(client: str) -> List[str]:
    """Every saved template id for this client, sorted - `[]` (not an
    error) if this client has no `task_templates/` folder at all yet."""
    templates_dir = _templates_dir(client)
    if not templates_dir.exists():
        return []
    return sorted(p.stem for p in templates_dir.glob("*.json"))


def delete_template(client: str, template_id: str) -> None:
    path = _templates_dir(client) / f"{template_id}.json"
    if path.exists():
        path.unlink()


def template_to_node_tree(template: Dict[str, Any]) -> Tuple[Dict[str, Any], Any]:
    """Adapts one authored JSON template into `(by_id, root_node)` -
    exactly the shape `engine.copy_subtree(dynalist, file_id, by_id, node,
    target_parent_id, index)` already expects (it only ever READS
    `by_id`/`node`, per that function's own docstring, so a synthetic,
    never-persisted source works unchanged).

    Assigns SYNTHETIC ids (`"tmpl::0"`, `"tmpl::1"`, ...) - never real,
    never written anywhere, valid only within one `copy_subtree()` call.
    Nodes are plain `types.SimpleNamespace` objects (same pattern
    `engine.py`'s own `assign_task_ids()` already uses for a synthetic
    node) - not a real `DynalistNode`/markdown `Node`, since
    `copy_subtree()` never checks the TYPE, only reads `.content`/`.note`/
    `.checked`/`.checkbox`/`.color`/`.children` - one shape serves every
    connector, no provider-specific import needed here at all.

    `checkbox` defaults to True, not False - real design constraint found
    writing this function's own real-IO test:
    `markdown_client.py`'s own `_parse_items_at_level()` deliberately
    DROPS a nested bullet with no checkbox rather than filing it as a
    child ("a non-checkbox bullet found nested under a task... is silently
    dropped rather than mis-filed as a child" - that module's own
    docstring) - a `checkbox=False` template step's own children would
    silently vanish on the very first read-back against that connector.
    Every real task/step in this family already has a checkbox anyway, so
    True is also just the correct default on its own terms, not only a
    workaround."""
    by_id: Dict[str, Any] = {}
    counter = [0]

    def build(node_dict: Dict[str, Any]) -> str:
        node_id = f"tmpl::{counter[0]}"
        counter[0] += 1
        children_ids = [build(child) for child in node_dict.get("children", [])]
        by_id[node_id] = types.SimpleNamespace(
            id=node_id,
            content=node_dict.get("title", ""),
            note=node_dict.get("note", ""),
            checked=False,
            checkbox=True,
            color=0,
            heading=0,
            children=children_ids,
        )
        return node_id

    root_id = build(template)
    return by_id, by_id[root_id]
