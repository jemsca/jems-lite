
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))
sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import engine  # noqa: E402
import task_fields  # noqa: E402
import template_store  # noqa: E402

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))
from shared.message_links import (  # noqa: E402
    add_message_reference, message_references, referenced_conversation_ids,
    referenced_message_ids,
)
from shared.config import connector_loader  # noqa: E402
from shared.config import action_loader  # noqa: E402
from migrate.context_resolve import verify_expected_title  # noqa: E402

PROVIDERS_ROOT = REPO_ROOT / "providers"

HUB_CLI = _JEMS_ROOT / "cli.py"

TOOL_NAME = "tasks"


def _load_json(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _save_client_config(client: str, data: dict) -> None:
    path = CLIENTS_ROOT / client / "tasks.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_client_config(client: str) -> dict:
    return _load_json(CLIENTS_ROOT / client / "tasks.json")


def load_jems_config(client: str) -> dict:
    return _load_json(CLIENTS_ROOT / client / "jems.json")


def load_task_system(name: str) -> dict:
    return _load_json(REPO_ROOT / "task_systems" / f"{name}.json")


def load_tag_set(name: str) -> dict:
    return _load_json(REPO_ROOT / "tag_sets" / f"{name}.json")


def _context_config(client_config: dict, context: str) -> dict:
    contexts = client_config.get("contexts", {})
    if context not in contexts:
        raise SystemExit(
            f"ERROR: no context {context!r} in this client's tasks.json. "
            f"Known contexts: {list(contexts)}"
        )
    return contexts[context]


def _session_tag(client_config: dict, context_config: dict) -> str:
    """The title tag `session-sweep` looks for: the context's own
    `session_tag`, else the client's top-level `session_tag`, else `#agent`."""
    tag = context_config.get("session_tag") or client_config.get("session_tag") or engine.DEFAULT_SESSION_TAG
    try:
        engine.session_tag_pattern(tag)
    except ValueError as exc:
        raise SystemExit(f"ERROR: tasks.json session_tag: {exc}")
    return tag


def _checkbox_settings(context_config: dict, provider_cls=None) -> Optional[dict]:
    """Checkbox defaults are provider-neutral, per-context task shape.

    No setting keeps the historical default for newly-created nodes (checked
    task shape) and leaves copied template nodes unchanged.
    """
    if "checkboxes" not in context_config:
        return None
    settings = context_config.get("checkboxes", {})
    allowed = {"parent_tasks", "child_steps"}
    if (
        not isinstance(settings, dict)
        or set(settings) - allowed
        or any(type(value) is not bool for value in settings.values())
    ):
        raise SystemExit(
            "ERROR: checkboxes must be an object containing only boolean "
            "'parent_tasks' and 'child_steps' values."
        )
    if (
        settings.get("child_steps", True) is False
        and provider_cls is not None
        and not getattr(provider_cls, "supports_non_checkbox_children", False)
    ):
        raise SystemExit(
            f"ERROR: provider {provider_cls.__name__} cannot represent child steps "
            "without checkboxes."
        )
    return {
        "parent_tasks": settings.get("parent_tasks", True),
        "child_steps": settings.get("child_steps", True),
    }


def resolve_local_doc_ref(provider_cls, doc_ref, instance_config: dict, clients_root: Path):
    """A provider whose doc_ref is a local file path (markdown) reads a
    relative path against the clients root, so 'dev/tasks.md' works on
    Windows and Linux alike. An absolute path is kept as is. A context
    with a files_instance keeps its path relative to that #files
    instance instead."""
    if not getattr(provider_cls, "doc_ref_is_local_path", False):
        return doc_ref
    if instance_config.get("files_instance") is not None:
        return doc_ref
    if not isinstance(doc_ref, str) or not doc_ref:
        return doc_ref
    path = Path(doc_ref)
    if path.is_absolute() or re.match(r"^[A-Za-z]:[\\/]", doc_ref):
        return doc_ref
    return str(Path(clients_root) / path)


def _connector_for(client: str, context: str):
    """(provider_instance, provider_cls, doc_ref, color_codes) for this client's context - resolved via jems.json + this repo's OWN providers/ (Dynalist/markdown, tool-owned."""
    jems_config = load_jems_config(client)
    instances = jems_config.get("tools", {}).get(TOOL_NAME, {}).get("instances", {})
    if context not in instances:
        raise SystemExit(
            f"ERROR: no {TOOL_NAME!r} instance {context!r} in this client's jems.json. "
            f"Known: {list(instances)}"
        )
    instance_config = instances[context]
    connector_name = instance_config["connector"]
    try:
        provider, doc_ref = connector_loader.build_client(
            connector_name, instance_config, PROVIDERS_ROOT,
            auth_profiles=jems_config.get("auth_profiles"),
        )
        provider_cls, _ = connector_loader.load_connector(connector_name, PROVIDERS_ROOT)
    except connector_loader.ConnectorError as e:
        raise SystemExit(f"ERROR: {e}")
    expected_title = instance_config.get("expected_title")
    if expected_title is not None:
        verify_expected_title(provider, doc_ref, client, context, expected_title)
    doc_ref = resolve_local_doc_ref(provider_cls, doc_ref, instance_config, CLIENTS_ROOT)
    color_codes = connector_loader.load_connector_colors(connector_name, PROVIDERS_ROOT)
    files_instance_name = instance_config.get("files_instance")
    if files_instance_name is not None:
        from hub_files_provider import HubFilesProvider
        configure = getattr(provider, "configure_file_client", None)
        if configure is None:
            raise SystemExit(
                f"ERROR: task provider {connector_name!r} cannot use files_instance "
                f"{files_instance_name!r}"
            )
        configure(HubFilesProvider(client, files_instance_name))
    return provider, provider_cls, doc_ref, color_codes


def _find_tag_definition(context_config: dict, tag: str) -> Optional[dict]:
    for tag_set_name in context_config.get("tag_sets", []):
        tag_set = load_tag_set(tag_set_name)
        if tag in tag_set.get("tags", {}):
            return tag_set["tags"][tag]
    return None


# Waits before each re-read when a provider's listing can lag behind a write
# (listing_may_lag), e.g. a GitHub issue created a moment ago.
_LAG_RETRY_DELAYS = (1.0, 2.0, 4.0)
_sleep = time.sleep


def _read_doc_with_node(provider, provider_cls, doc_ref, node_id: Optional[str]):
    """read_doc + index_nodes. When node_id is missing and the provider
    declares `listing_may_lag`, re-reads after each of _LAG_RETRY_DELAYS, so
    an id printed by the previous command is found once the listing
    catches up. Returns (doc, by_id); the caller reports a still-missing id."""
    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    if node_id is None or node_id in by_id or not getattr(provider_cls, "listing_may_lag", False):
        return doc, by_id
    for delay in _LAG_RETRY_DELAYS:
        _sleep(delay)
        doc = provider.read_doc(doc_ref)
        by_id = provider.index_nodes(doc["nodes"])
        if node_id in by_id:
            break
    return doc, by_id


def add_task(
    client: str, context: str, content: str, note: str = "", bucket: Optional[str] = None,
    tag: Optional[str] = None, due: Optional[str] = None, priority: Optional[str] = None,
    parent: Optional[str] = None, start: Optional[str] = None, end: Optional[str] = None,
    custom_fields: Optional[Dict[str, Any]] = None, attachments: Optional[List[str]] = None,
) -> str:
    """`parent`, if given, is an existing task's own id (from `list`'s or a prior `add`'s output) - the new task becomes its SUBTASK instead of a new top-level task in a bucket, and `bucket` is ignored."""
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    task_system = load_task_system(client_config["task_system"])
    provider, provider_cls, doc_ref, color_codes = _connector_for(client, context)

    doc, by_id = _read_doc_with_node(provider, provider_cls, doc_ref, parent)
    root_id = doc["nodes"][0]["id"]

    task_ids_cfg = context_config.get("task_ids") or {}
    assigned_id: Optional[int] = None
    if task_ids_cfg.get("enabled") and not parent:
        # subtasks are never numbered - matches the established
        # convention, the real-world precedent this id scheme was built from
        # (see task_fields.py's own docstring).
        assigned_id = task_ids_cfg.get("next_id")
        if assigned_id is None:
            assigned_id = engine.seed_next_task_id(provider, doc_ref, client_cls=provider_cls)
            print(f"  (seeding task_ids.next_id at {assigned_id} - first activation for this context)")
        content = task_fields.compose_task_id(content, assigned_id)

    if tag:
        tag_def = _find_tag_definition(context_config, tag)
        if tag_def is None:
            print(f"  (warning: tag {tag!r} not found in context {context!r}'s tag sets {context_config.get('tag_sets')} - adding as plain text)")
        content = f"{content} {tag}".strip()

    content = task_fields.compose_task_line(content, priority=priority)
    note = task_fields.compose_note_with_fields(
        note, due=due, start=start, end=end, custom_fields=custom_fields, attachments=attachments,
    )

    if parent:
        target = by_id.get(parent)
        if target is None:
            raise SystemExit(f"ERROR: no task {parent!r} found in {client}/{context}'s document.")
        target_label = f"subtask of {target.content!r}"
    else:
        target_bucket_title = bucket or context_config.get("new_item_bucket") or task_system["new_item"]["bucket"]
        target = provider_cls.find_child_by_content(by_id, root_id, target_bucket_title)
        if target is None:
            raise SystemExit(
                f"ERROR: no bucket {target_bucket_title!r} found in {client}/{context}'s document. "
                f"Known buckets: {context_config.get('buckets')}"
            )
        target_label = repr(target_bucket_title)

    # The task system's new_item position and colour mark a new top-level
    # task for triage. A subtask is a step in an existing task: it goes
    # last, in the order given, with no colour.
    if parent:
        color_code, index = 0, -1
    else:
        color_name = task_system["new_item"].get("color", "none")
        color_code = color_codes.get(color_name, 0)
        index = 0 if task_system["new_item"].get("position", "top") == "top" else -1

    checkboxes = _checkbox_settings(context_config, provider_cls)
    checkbox = (
        checkboxes["child_steps"] if parent else checkboxes["parent_tasks"]
    ) if checkboxes is not None else True
    new_id = provider.insert_node(
        doc_ref, target.id, content, note=note, index=index, color=color_code,
        checkbox=checkbox,
    )
    print(f"+ added to {target_label}: {content} (id {new_id})")

    if assigned_id is not None:
        # context_config is the SAME dict object nested inside client_config
        # (see _context_config) - mutating it here and saving client_config
        # writes this one field back without disturbing anything else.
        context_config.setdefault("task_ids", {})["next_id"] = assigned_id + 1
        _save_client_config(client, client_config)

    return new_id


@dataclass
class NodeMatch:
    """One node whose note matched a scan_notes() pattern. `task_root_id` is
    the nearest checkbox-node ancestor (or `node_id` itself, if the matched
    node IS a checkbox/task node) - a connector doing dedup only needs to know
    a match exists; one doing thread-grouping or reply-sent detection needs
    the enclosing task to act on."""
    node_id: str
    task_root_id: str
    content: str
    note: str
    match: str


def scan_notes(client: str, context: str, pattern: str, bucket: Optional[str] = None) -> List[NodeMatch]:
    """Whole-document (or one bucket's subtree, via `bucket`) regex scan over
    every node's note. Generalizes two of source workflow's own sync_inbox_triage.py
    functions into one primitive: `already_triaged_ids` (dedup - does a
    message-id tag exist ANYWHERE in the doc, since a promoted/moved task
    keeps its tag wherever it lands) and `_open_task_conversation_map`
    (conversation-id -> open task, for thread-grouping). A caller distinguishes
    which job it's doing by its own `pattern` and what it does with the
    result, not by a mode flag here - this is deliberately just "find notes
    matching X," the read-side counterpart to update_task()."""
    provider, provider_cls, doc_ref, _ = _connector_for(client, context)

    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]

    start_id = root_id
    if bucket:
        b = provider_cls.find_child_by_content(by_id, root_id, bucket)
        if b is None:
            return []
        start_id = b.id

    regex = re.compile(pattern)
    matches: List[NodeMatch] = []

    def walk(node_id: str, parent_is_checkbox: bool, task_root_id: Optional[str]) -> None:
        node = by_id.get(node_id)
        if node is None:
            return
        # A task root is a checkbox node whose own PARENT is a plain
        # container, not another checkbox - a step is also a checkbox node
        # (checked/unchecked, same as its task), so "is a checkbox" alone
        # doesn't distinguish a task from one of its own steps. Same rule
        # source workflow's own _task_root() uses (walking up instead of down, since it
        # has no whole-doc traversal already in progress the way this does).
        this_task_root = node_id if (node.checkbox and not parent_is_checkbox) else task_root_id
        m = regex.search(node.note or "")
        if m:
            matches.append(NodeMatch(
                node_id=node_id, task_root_id=this_task_root or node_id,
                content=node.content, note=node.note, match=m.group(0),
            ))
        for child_id in node.children:
            walk(child_id, node.checkbox, this_task_root)

    start = by_id.get(start_id)
    if start:
        for child_id in start.children:
            walk(child_id, start.checkbox, None)
    return matches


_MSG_TAG_RE = re.compile(r"\[msg:([^\]]+)\]")
_MSG_DEEPLINK_TEMPLATE = "https://outlook.office.com/mail/deeplink/read/{}"
_MSG_DEEPLINK_RE = re.compile(r"outlook\.office\.com/mail/(?:[^/\s]+/)?deeplink/read/([^)#?\s]+)")
_CONV_TAG_RE = re.compile(r"conv:([^\]@#)\s]+)(?:@([^\]#)\s]+))?")


def extract_message_ids(text: str) -> Set[str]:
    """Every message id embedded in a task's Subject link or legacy tag - the task provider's own generic "which real-world message(s) does this task reference" primitive."""
    ids = referenced_message_ids(text or "")
    ids.update(m.group(1) for m in _MSG_DEEPLINK_RE.finditer(text or ""))
    ids.update(m.group(1) for m in _MSG_TAG_RE.finditer(text or ""))
    return ids


def extract_conversation_tag(text: str) -> Optional[Tuple[str, Optional[str]]]:
    """Read the conversation id from a Subject link or legacy conversation tag."""
    for _, conversation_id, tagged_at in message_references(text or ""):
        if conversation_id:
            return conversation_id, tagged_at
    m = _CONV_TAG_RE.search(text or "")
    if not m:
        return None
    return m.group(1), m.group(2)


def extract_conversation_ids(text: str) -> Set[str]:
    ids = referenced_conversation_ids(text or "")
    tag = _CONV_TAG_RE.search(text or "")
    if tag:
        ids.add(tag.group(1))
    return ids


def format_conversation_tag(conversation_id: str, tagged_at: str) -> str:
    """The exact fragment `extract_conversation_tag()` reads back - a synthesizer (e.g."""
    return f"conv:{conversation_id}@{tagged_at}"


def format_message_tag(message_id: str) -> str:
    return f"[msg:{message_id}]"


def format_message_link(
    url: str, message_id: str, conversation_id: Optional[str] = None,
    tagged_at: Optional[str] = None,
) -> str:
    return add_message_reference(url, message_id, conversation_id, tagged_at)


def all_recorded_message_ids(client: str, context: str) -> Set[str]:
    """Every message id already embedded in ANY node's note across the WHOLE document - deliberately not scoped to one bucket, since a promoted/moved task keeps its own tag wherever it lands."""
    ids: Set[str] = set()
    scan_pattern = rf"(?:\[msg:[^\]]+\]|jems_message_id=|{_MSG_DEEPLINK_RE.pattern})"
    for nm in scan_notes(client, context, scan_pattern):
        ids.update(extract_message_ids(nm.note or ""))
    return ids


def conversation_task_map(client: str, context: str, buckets: List[str]) -> Dict[str, str]:
    """`conversation_id -> enclosing task's root node id`, scanned across the given buckets."""
    conv_map: Dict[str, str] = {}
    for bucket_name in buckets:
        if not bucket_name:
            continue
        for nm in scan_notes(
            client, context, r"(?:jems_conversation_id=|conv:)[^\s\]#)&]+",
            bucket=bucket_name,
        ):
            for conversation_id in referenced_conversation_ids(nm.note or ""):
                conv_map[conversation_id] = nm.task_root_id
            tag = extract_conversation_tag(nm.note or "")
            if tag:
                conv_map[tag[0]] = nm.task_root_id
    return conv_map


def migrate_message_links(client: str, context: str, *, commit: bool = False) -> int:
    """Replace legacy [msg:<id>] markers with Outlook deeplinks in task notes."""
    provider, _, doc_ref, _ = _connector_for(client, context)
    doc = provider.read_doc(doc_ref)
    changed = 0
    for raw_node in doc["nodes"]:
        note = raw_node.get("note") or ""
        if not _MSG_TAG_RE.search(note):
            continue
        new_note = _MSG_TAG_RE.sub(
            lambda match: f"[Message]({_MSG_DEEPLINK_TEMPLATE.format(match.group(1))})",
            note,
        )
        changed += 1
        verb = "+" if commit else "~"
        print(f"  {verb} {raw_node['id']}: {raw_node.get('content', '')!r}")
        if commit:
            provider.edit_node(doc_ref, raw_node["id"], note=new_note)
    return changed


def update_task(
    client: str, context: str, node_id: str, *,
    append_note: Optional[str] = None, insert_step: Optional[str] = None,
    set_color: Optional[int] = None, mark_checked: Optional[bool] = None,
    title: Optional[str] = None, notes: Optional[str] = None,
    due: Optional[str] = None, priority: Optional[str] = None,
    start: Optional[str] = None, end: Optional[str] = None,
    custom_fields: Optional[Dict[str, Any]] = None, attachments: Optional[List[str]] = None,
) -> Optional[str]:
    """Mutate an EXISTING node found via scan_notes()/list_tasks() (or any
    other known node id). Three families of kwarg, all no-ops if omitted,
    freely combinable:

    - `title`/`priority` - either given re-composes the task's own title
      line (task_fields.compose_task_line), keeping whichever of the two
      wasn't given as it currently is.
    - `due`/`start`/`end`/`custom_fields`/`attachments`/`notes` - any given
      re-composes the task's own note (task_fields.compose_note_with_fields) -
      each header field, plus the task's own free-text body, is otherwise
      kept as it currently is. `notes`/`custom_fields`/`attachments` each
      REPLACE wholesale when given (the free-text body, the whole custom-
      fields dict, the whole attachment list respectively) - there's no
      per-key merge for `custom_fields`, same "give me the new value" shape
      `notes` already has. The CLI `update` verb's own `--due`/`--start`/
      `--end`/`--custom-field`/`--attachment`/`--notes`.
    - `append_note`/`insert_step`/`set_color`/`mark_checked` - source workflow step-
      mutation primitives (`_mark_step_and_maybe_complete`,
      `_apply_conversation_message`'s append/insert), used by
      connectors/outlook/inbox_loop.py, not exposed as their own CLI
      flags. `append_note` ADDS to the existing note rather than replacing
      it (thread-history accumulation) - a different operation from
      `notes`, not a duplicate of it.

    Returns the new step's node id if `insert_step` was given, else None."""
    provider, provider_cls, doc_ref, _ = _connector_for(client, context)
    new_step_id = None
    insert_checkbox = None
    if insert_step is not None:
        context_config = _context_config(load_client_config(client), context)
        checkboxes = _checkbox_settings(context_config, provider_cls)
        insert_checkbox = checkboxes["child_steps"] if checkboxes is not None else True

    if title is not None or priority is not None:
        doc = provider.read_doc(doc_ref)
        by_id = provider.index_nodes(doc["nodes"])
        node = by_id.get(node_id)
        if node is None:
            raise SystemExit(f"ERROR: node {node_id!r} not found")
        cur_title, cur_priority = task_fields.parse_task_line(node.content)
        new_content = task_fields.compose_task_line(
            title if title is not None else cur_title,
            priority if priority is not None else cur_priority,
        )
        provider.edit_node(doc_ref, node_id, content=new_content)
        print(f"  + updated {node_id}: {new_content!r}")

    if any(v is not None for v in (due, notes, start, end, custom_fields, attachments)):
        doc = provider.read_doc(doc_ref)
        by_id = provider.index_nodes(doc["nodes"])
        node = by_id.get(node_id)
        if node is None:
            raise SystemExit(f"ERROR: node {node_id!r} not found")
        cur_due, cur_start, cur_end, cur_custom, cur_attachments, cur_rest = (
            task_fields.split_structured_fields(node.note)
        )
        new_note = task_fields.compose_note_with_fields(
            notes if notes is not None else cur_rest,
            due=due if due is not None else cur_due,
            start=start if start is not None else cur_start,
            end=end if end is not None else cur_end,
            custom_fields=custom_fields if custom_fields is not None else cur_custom,
            attachments=attachments if attachments is not None else cur_attachments,
        )
        provider.edit_node(doc_ref, node_id, note=new_note)
        print(f"  + updated note on {node_id}")

    if append_note is not None:
        doc = provider.read_doc(doc_ref)
        by_id = provider.index_nodes(doc["nodes"])
        node = by_id.get(node_id)
        if node is None:
            raise SystemExit(f"ERROR: node {node_id!r} not found")
        new_note = f"{node.note}\n{append_note}" if node.note else append_note
        provider.edit_node(doc_ref, node_id, note=new_note)
        print(f"  + appended to note of {node.content!r}")

    if insert_step is not None:
        new_step_id = provider.insert_node(
            doc_ref, node_id, insert_step, checkbox=insert_checkbox, index=-1,
        )
        print(f"  + inserted step {insert_step!r} under {node_id} (id {new_step_id})")

    if set_color is not None:
        provider.edit_node(doc_ref, node_id, color=set_color)
        print(f"  + set color={set_color} on {node_id}")

    if mark_checked is not None:
        provider.edit_node(doc_ref, node_id, checked=mark_checked)
        print(f"  + checked={mark_checked} on {node_id}")

    return new_step_id


def delete_task(client: str, context: str, node_id: str) -> None:
    provider, _, doc_ref, _ = _connector_for(client, context)
    provider.delete_node(doc_ref, node_id)
    print(f"- deleted {node_id}")


def move_task_to_bucket(client: str, context: str, task_id: str, bucket_name) -> None:
    """Moves an existing task into a named bucket or nested bucket path (e.g."""
    provider, provider_cls, doc_ref, _ = _connector_for(client, context)
    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    path = bucket_name if isinstance(bucket_name, list) else [bucket_name]
    if not path or any(not isinstance(segment, str) or not segment.strip() for segment in path):
        raise SystemExit(f"ERROR: invalid bucket path {bucket_name!r} for context {context!r}")

    def normalized(content: str) -> str:
        return re.sub(r"\s+\(\d+\)$", "", content).strip().casefold()

    parent_id = root_id
    target = None
    for segment in path:
        parent = by_id.get(parent_id)
        matches = [
            by_id[child_id] for child_id in (parent.children if parent else [])
            if not by_id[child_id].checkbox
            and normalized(by_id[child_id].content) == normalized(segment)
        ]
        if len(matches) != 1:
            target = None
            break
        target = matches[0]
        parent_id = target.id
    if target is None:
        raise SystemExit(f"ERROR: no unique bucket at path {bucket_name!r} for context {context!r}")
    provider.move_node(doc_ref, task_id, target.id, index=0)
    print(f"  + moved {task_id} -> {path!r}")


def move_task_under_task(client: str, context: str, task_id: str, parent_task_id: str) -> None:
    """Nest one task under another without allowing self/descendant cycles."""
    provider, _, doc_ref, _ = _connector_for(client, context)
    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    task = by_id.get(task_id)
    parent = by_id.get(parent_task_id)
    if task is None or parent is None or not task.checkbox or not parent.checkbox:
        raise SystemExit("ERROR: both the moved node and its parent must be existing checkbox tasks.")
    if task_id == parent_task_id:
        raise SystemExit("ERROR: a task cannot be moved under itself.")
    pending = [task_id]
    descendants: Set[str] = set()
    while pending:
        current_id = pending.pop()
        if current_id in descendants:
            continue
        descendants.add(current_id)
        current = by_id.get(current_id)
        if current is not None:
            pending.extend(current.children)
    if parent_task_id in descendants:
        raise SystemExit("ERROR: a task cannot be moved under one of its descendants.")
    provider.move_node(doc_ref, task_id, parent_task_id, index=0)
    print(f"  + nested {task_id} under {parent_task_id}")


def list_tasks(client: str, context: str, bucket: Optional[str] = None) -> None:
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    provider, provider_cls, doc_ref, _ = _connector_for(client, context)

    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]

    for title in ([bucket] if bucket else context_config.get("buckets", [])):
        node = provider_cls.find_child_by_content(by_id, root_id, title)
        if node is None:
            print(f"=== {title} (not found) ===")
            continue
        print(f"=== {node.content} ===")
        for child_id in node.children:
            child = by_id.get(child_id)
            if child is None:
                continue
            mark = "x" if child.checked else " "
            print(f"  [{mark}] {child.content}  ({child_id})")
            if child.note:
                due, rest = task_fields.split_due_from_note(child.note)
                if due:
                    print(f"      due: {due}")
                for paragraph in rest.split("\n\n"):
                    if paragraph:
                        print(f"      note: {paragraph}")


def sweep_context(client: str, context: str, commit: bool = False,
                   on_task_done: Optional[Callable[[str, str], None]] = None) -> dict:
    """Runs engine.sweep() (task-id assignment - opt-in - then recurring templates, move tasks - or, for a task system with `movement.mode: "in_place"`, flagging status via colour instead - file unsorted Done items, stale-Done cleanup, and bucket counts last) against a client's context; a context's own `movement` block overrides the task system's (for example `done_items_go_to`)."""
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    task_system = load_task_system(client_config["task_system"])
    # A context may override individual housekeeping settings (e.g. enable
    # stale_done_cleanup for one board) without editing the shared task system.
    housekeeping_override = context_config.get("housekeeping")
    if housekeeping_override:
        merged = dict(task_system.get("housekeeping", {}))
        for key, value in housekeeping_override.items():
            merged[key] = {**merged.get(key, {}), **value} if isinstance(value, dict) else value
        task_system = {**task_system, "housekeeping": merged}
    # Likewise movement (e.g. "done_items_go_to": "end" for a board that
    # keeps its newest Done items at the bottom; the default is "start").
    movement_override = context_config.get("movement")
    if movement_override:
        task_system = {**task_system, "movement": {**task_system.get("movement", {}), **movement_override}}
    status_buckets = context_config.get("status_buckets")
    if not status_buckets:
        raise SystemExit(
            f"ERROR: context {context!r} has no 'status_buckets' configured - "
            f"sweep needs at least a 'doing' and 'done' role mapped to real bucket names."
        )
    done_archive = context_config.get("done_archive")
    task_ids_cfg = context_config.get("task_ids")
    platform = load_jems_config(client).get("platform")
    provider, provider_cls, doc_ref, color_codes = _connector_for(client, context)
    result = engine.sweep(
        provider, doc_ref, task_system, status_buckets, done_archive=done_archive, commit=commit,
        client_cls=provider_cls, color_codes=color_codes,
        task_ids=task_ids_cfg, buckets=context_config.get("buckets"), platform=platform,
        checkboxes=_checkbox_settings(context_config, provider_cls),
        on_task_done=on_task_done,
        done_only_buckets=context_config.get("complete_from_buckets"),
    )

    if commit and task_ids_cfg and task_ids_cfg.get("enabled") and result.get("task_ids_next") is not None:
        context_config.setdefault("task_ids", {})["next_id"] = result["task_ids_next"]
        _save_client_config(client, client_config)

    from message_actions import sweep_message_actions

    result["message_actions"] = sweep_message_actions(client, context, commit=commit)
    return result


def run_auto(client: str, context: str, commit: bool = False) -> dict:
    """Scans for candidates via `engine.find_auto_candidates()` - each context task's own CURRENT (first not-done) step, if colored for the "auto" (`vetted_for_unattended_automation`) role (orange, in kanban.json - "auto" names the ROLE, not the color) - then acts on each by its own `kind`: - "action": dispatches through the EXISTING `hub/cli.py <tool> <cli_action> --client --context --source-task-id --commit` passthrough, but only once it passes BOTH of `action_loader`'s own gates (the acting tool has vetted the action; THIS client's own jems.json allows it) - unchanged from this function's original behaviour."""
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    task_system = load_task_system(client_config["task_system"])
    status_buckets = context_config.get("status_buckets")
    if not status_buckets:
        raise SystemExit(
            f"ERROR: context {context!r} has no 'status_buckets' configured - "
            f"run-auto needs at least a 'doing'/'waiting' role mapped to real bucket names."
        )
    provider, provider_cls, doc_ref, color_codes = _connector_for(client, context)
    candidates = engine.find_auto_candidates(
        provider, doc_ref, task_system, status_buckets, client_cls=provider_cls, color_codes=color_codes,
    )

    green_name = task_system["colors"].get("step_done_not_checked")
    green_code = color_codes.get(green_name, 0) if green_name else 0
    invoked = skipped_not_vetted = skipped_not_allowlisted = 0

    for c in candidates:
        kind = c["kind"]

        if kind == "action":
            tool, name = c["action_tool"], c["action_name"]
            action = action_loader.find_action(tool, name)
            if action is None:
                print(f"  ! skip {c['step_content']!r}: {tool!r} hasn't vetted an action named {name!r}")
                skipped_not_vetted += 1
                continue
            if not action_loader.is_allowlisted(client, tool, name):
                print(f"  ! skip {c['step_content']!r}: client {client!r} hasn't allowlisted {tool}.{name}")
                skipped_not_allowlisted += 1
                continue

            verb = "+ invoke" if commit else "[dry-run] would invoke"
            print(f"  {verb} {tool}.{name} for {c['step_content']!r} (task {c['task_content']!r})")
            if not commit:
                continue

            args = [
                sys.executable, str(HUB_CLI), tool, action["cli_action"],
                "--client", client, "--context", context,
                "--source-task-id", c["task_id"], "--commit",
            ]
            # Most actions need only the stable task id. A narrowly-scoped
            # action may opt in to the task title as one explicit input (for
            # example, the member name on a withdrawal task). Keep this
            # manifest-controlled so unrelated CLIs never receive unknown
            # flags or task text they did not ask for.
            content_arg = action.get("source_task_content_arg")
            if content_arg is not None:
                if (
                    not isinstance(content_arg, str)
                    or not re.fullmatch(r"--[a-z][a-z0-9-]*", content_arg)
                ):
                    print(f"    ! invalid source_task_content_arg in {tool}.{name}; step left as-is")
                    continue
                args.extend([content_arg, c["task_content"]])
            result = subprocess.run(args)
            if result.returncode == 0:
                update_task(client, context, c["step_id"], set_color=green_code)
                invoked += 1
            else:
                print(f"    ! {tool}.{name} exited {result.returncode} - step left as-is, not marked done")
            continue

        # kind == "command"
        verb = "+ run" if commit else "[dry-run] would run"
        print(f"  {verb} command for {c['step_content']!r} (task {c['task_content']!r}): {c['command']}")
        if not commit:
            continue

        result = subprocess.run(c["command"], shell=True)
        if result.returncode == 0:
            update_task(client, context, c["step_id"], set_color=green_code)
            invoked += 1
        else:
            print(f"    ! command exited {result.returncode} - step left as-is, not marked done")

    return {
        "invoked": invoked,
        "skipped_not_vetted": skipped_not_vetted,
        "skipped_not_allowlisted": skipped_not_allowlisted,
    }


def translate_auto(client: str, context: str, commit: bool = False) -> dict:
    """Phase C's `#tool action -flags` vocabulary, the write half: finds every current auto-colored step whose note is an UNTRANSLATED vocabulary line (`engine.find_untranslated_auto_vocab_steps()` - a SEPARATE scan from `engine.find_auto_candidates()`, which deliberately excludes exactly these - not yet mechanically runnable, so `run-auto` would never have tried them anyway), and calls `engine.translate_auto_command_notes()` to render and append the concrete command for this client's own declared `platform` (`jems.json`'s own `platform` field)."""
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    task_system = load_task_system(client_config["task_system"])
    status_buckets = context_config.get("status_buckets")
    if not status_buckets:
        raise SystemExit(
            f"ERROR: context {context!r} has no 'status_buckets' configured - "
            f"translate-auto needs at least a 'doing'/'waiting' role mapped to real bucket names."
        )
    platform = load_jems_config(client).get("platform")
    if not platform:
        raise SystemExit(
            f"ERROR: client {client!r}'s jems.json has no 'platform' field configured - "
            f"translate-auto needs one to know which command template to render."
        )
    provider, provider_cls, doc_ref, color_codes = _connector_for(client, context)
    step_ids = engine.find_untranslated_auto_vocab_steps(
        provider, doc_ref, task_system, status_buckets, client_cls=provider_cls, color_codes=color_codes,
    )
    return engine.translate_auto_command_notes(provider, doc_ref, step_ids, platform, commit=commit)


def list_templates(client: str) -> list:
    """Read-only wrapper around `template_store.list_templates()` - every
    saved template id for this client. No `--context` - a template is
    client-wide, not scoped to one board."""
    return template_store.list_templates(client)


def show_template(client: str, template_id: str) -> dict:
    """Read-only wrapper around `template_store.load_template()` - the
    raw authored JSON for one template."""
    return template_store.load_template(client, template_id)


def save_template(client: str, template_id: str, file_path: str, commit: bool = False) -> dict:
    with open(file_path, encoding="utf-8") as f:
        data = json.load(f)
    verb = "+ save" if commit else "[dry-run] would save"
    print(f"  {verb} template {template_id!r} for client {client!r}: {data.get('title', '(no title)')!r}")
    if commit:
        template_store.save_template(client, template_id, data)
    return data


def delete_template(client: str, template_id: str, commit: bool = False) -> None:
    verb = "+ delete" if commit else "[dry-run] would delete"
    print(f"  {verb} template {template_id!r} for client {client!r}")
    if commit:
        template_store.delete_template(client, template_id)


def instantiate_template(client: str, context: str, template_id: str, bucket: str, commit: bool = False):
    """Materializes a saved JSON template (Phase C6) into a real bucket in
    this client's context, via `template_store.template_to_node_tree()` +
    the EXISTING `engine.copy_subtree()` - no new copy engine. Dry-run by
    default, same convention as every other write path in this file.
    Returns the new top-level task's own real node id on `--commit`, else
    None (dry-run previews only)."""
    template = template_store.load_template(client, template_id)
    by_id, root = template_store.template_to_node_tree(template)

    provider, provider_cls, doc_ref, _color_codes = _connector_for(client, context)
    doc = provider.read_doc(doc_ref)
    doc_by_id = provider_cls.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    target = provider_cls.find_child_by_content(doc_by_id, root_id, bucket)
    if target is None:
        raise SystemExit(f"ERROR: bucket {bucket!r} not found in client {client!r}'s context {context!r}.")

    verb = "+ instantiate" if commit else "[dry-run] would instantiate"
    print(f"  {verb} template {template_id!r} into {bucket!r}: {root.content!r} ({len(root.children)} step(s))")
    if not commit:
        return None
    context_config = _context_config(load_client_config(client), context)
    return engine.copy_subtree(
        provider, doc_ref, by_id, root, target.id, index=0,
        checkboxes=_checkbox_settings(context_config, provider_cls),
    )


def _path_segment_matches(segment: str, node_id: str, content: str, child_index: Optional[int] = None) -> bool:
    """Return whether a task-path segment identifies one node."""
    segment = segment.strip()
    if not segment:
        return False
    if segment == node_id:
        return True
    if child_index is not None and segment.startswith("#") and re.fullmatch(r"#\d+", segment):
        if child_index == int(segment[1:]):
            return True
    task_id, title = task_fields.parse_task_id(content or "")
    if task_id is not None and segment.lstrip("#") == str(task_id):
        return True
    return segment.casefold() == (content or "").casefold()


def _session_candidate_matches_path(candidate: dict, path: str) -> bool:
    """Match a nested `task > subtask > ...` path against a session-sweep candidate."""
    segments = [segment.strip() for segment in path.split(">")]
    if not segments or any(not segment for segment in segments):
        raise SystemExit("ERROR: --path must be `task ID or name[ > task ID or name ...]`.")

    path_entries = candidate.get("path")
    if path_entries is None:
        path_entries = [(candidate["task_id"], candidate["task_content"], None)]
        if candidate.get("matched_on") == "step":
            path_entries.append((candidate["step_id"], candidate["step_content"], None))
    else:
        path_entries = [
            (entry[0], entry[1], entry[2]) if len(entry) == 3 else (entry[0], entry[1], None)
            for entry in path_entries
        ]

    if len(segments) > len(path_entries):
        return False

    for idx, segment in enumerate(segments):
        node_id, content, child_index = path_entries[idx]
        if not _path_segment_matches(segment, node_id, content, child_index=child_index):
            return False
    return True


def _path_candidates_for_doc(provider, provider_cls, doc_ref, buckets: list) -> list:
    """Return every task/step path in a context, regardless of session tag.
    Used when an explicit `--path` is supplied: the caller is selecting a
    concrete target, so the path itself is treated as the AI focus even if the
    node isn't tagged session yet."""
    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    candidates = []

    def walk(node_id: str, task_id: str, task_content: str, bucket_title: str, path_entries: list, child_index: Optional[int] = None) -> None:
        node = by_id.get(node_id)
        if node is None:
            return
        node_path = list(path_entries)
        current_path = node_path + [(node_id, node.content, child_index)]
        if node_id != task_id:
            candidate = {
                "bucket": bucket_title,
                "task_id": task_id,
                "task_content": task_content,
                "matched_on": "step",
                "step_id": node_id,
                "step_content": node.content,
                "path": current_path,
            }
            candidates.append(candidate)
        else:
            candidates.append({
                "bucket": bucket_title,
                "task_id": task_id,
                "task_content": task_content,
                "matched_on": "task",
                "path": current_path,
            })
        for idx, child_id in enumerate(node.children, start=1):
            walk(child_id, task_id, task_content, bucket_title, current_path, child_index=idx)

    for bucket_title in buckets:
        bucket = provider_cls.find_child_by_content(by_id, root_id, bucket_title)
        if bucket is None:
            continue
        for task_id in bucket.children:
            task = by_id.get(task_id)
            if task is None:
                continue
            walk(task.id, task.id, task.content, bucket_title, [])
    return candidates


def session_sweep(client: str, context: str, path: Optional[str] = None) -> list:
    """Discover session-tagged task/steps for the interactive AI phase.

    The tag is `#agent` unless the context or client sets `session_tag` in
    tasks.json (`_session_tag`). This remains the read side;
    ``apply_ai_response`` is the explicit write side used by the CLI's
    response flags. Scans the context's own FULL bucket list (`tasks.json`'s
    `buckets`, not just `status_buckets`' doing/waiting/done subset).
    """
    client_config = load_client_config(client)
    context_config = _context_config(client_config, context)
    buckets = context_config.get("buckets")
    if not buckets:
        raise SystemExit(f"ERROR: context {context!r} has no 'buckets' configured.")
    session_tag = _session_tag(client_config, context_config)
    provider, provider_cls, doc_ref, _color_codes = _connector_for(client, context)
    candidates = engine.find_session_candidates(provider, doc_ref, buckets, client_cls=provider_cls,
                                                session_tag=session_tag)
    if path is not None:
        matches = [candidate for candidate in candidates if _session_candidate_matches_path(candidate, path)]
        if matches:
            return matches
        # An explicit path is treated as the AI focus even when the node is not
        # yet tagged session; the selection itself is the instruction to review it.
        path_candidates = _path_candidates_for_doc(provider, provider_cls, doc_ref, buckets)
        return [candidate for candidate in path_candidates if _session_candidate_matches_path(candidate, path)]
    return candidates


_AI_STATUS_RE = re.compile(r"(?im)^\s*AI\s*:\s*(Completed|Blocked|In[\s-]+Progress)\b")
_AI_STATUS_CANONICAL = {
    "completed": "AI: Completed",
    "blocked": "AI: Blocked",
    "in progress": "AI: In Progress",
}


def _ai_status(note: str) -> Optional[str]:
    match = _AI_STATUS_RE.search(note or "")
    if not match:
        return None
    status = re.sub(r"[\s-]+", " ", match.group(1)).casefold()
    return status


_SIGNATURE_PREFIX = "\u2014 "


def _node_ai_status(node) -> Optional[str]:
    """The node's current AI status. On a provider with comments, the newest
    comment carrying an AI status wins over the note, because comments are
    appended after the note was written; otherwise the note decides."""
    for body in reversed(getattr(node, "comments", None) or []):
        status = _ai_status(body)
        if status is not None:
            return status
    return _ai_status(getattr(node, "note", "") or "")


def _node_ai_status_from_comment(node) -> bool:
    """True when the node's current AI status comes from a comment."""
    return any(_ai_status(body) for body in getattr(node, "comments", None) or [])


def _latest_ai_comment(node) -> str:
    for body in reversed(getattr(node, "comments", None) or []):
        if _ai_status(body) is not None:
            return body
    return ""


def _strip_signature(text: str) -> str:
    """Drop a trailing signature line added by _signed()."""
    head, sep, tail = (text or "").rstrip().rpartition("\n\n")
    return head if sep and tail.startswith(_SIGNATURE_PREFIX) else (text or "")


def _signed(text: str, signature: Optional[str]) -> str:
    """Append a signature line ("\u2014 <name>") to an AI comment. A token
    acting for a person posts under that person's account, so the agent's
    name has to be in the text."""
    return f"{text}\n\n{_SIGNATURE_PREFIX}{signature.strip()}" if signature and signature.strip() else text


def _comments_on(provider, node_id: str) -> bool:
    """True when this provider records AI responses as comments on node_id."""
    can_comment = getattr(provider, "can_comment", None)
    return (
        bool(getattr(provider, "supports_comments", False))
        and callable(can_comment)
        and bool(can_comment(node_id))
    )


def _canonical_ai_note(note: str) -> Optional[str]:
    """Return an AI note with the required status prefix, or None."""
    stripped = note.strip()
    match = _AI_STATUS_RE.match(stripped)
    if match:
        status = re.sub(r"[\s-]+", " ", match.group(1)).casefold()
        detail = stripped[match.end():].lstrip(" :-")
        return f"{_AI_STATUS_CANONICAL[status]}{f' - {detail}' if detail else ''}"
    if stripped.casefold().startswith("ai:"):
        return f"AI: In Progress - {stripped[3:].strip()}"
    return f"AI: In Progress - {stripped}"


_AI_STATUS_LINE_RE = re.compile(r"(?im)^[ \t]*AI[ \t]*:[ \t]*(Completed|Blocked|In[ \t-]+Progress)\b")


def _replace_ai_status(note: str, status: str) -> str:
    """Replace the first AI status while preserving its explanation and any
    structured header lines (such as the due date) above it."""
    match = _AI_STATUS_LINE_RE.search(note or "")
    if not match:
        return note
    head = (note or "")[:match.start()]
    detail = (note or "")[match.end():].lstrip(" :-")
    return f"{head}{status}{f' - {detail}' if detail else ''}"


def _signed_inline(text: str, signature: Optional[str]) -> str:
    """Append "\u2014 <name>" to the end of an AI note written into a task's
    own note. Inline, not a separate paragraph, so it stays with the note
    on providers that store one line per paragraph."""
    if not signature or not signature.strip():
        return text
    suffix = f"{_SIGNATURE_PREFIX}{signature.strip()}"
    return text if text.rstrip().endswith(suffix) else f"{text.rstrip()} {suffix}"


def _with_ai_note(note: str, ai_note: str) -> str:
    """Put an AI note at the top of a task's own note, after its structured
    header lines (due date, start, end, custom fields, attachments), which
    readers parse only from the start of the note."""
    if not note:
        return ai_note
    paragraphs = note.split("\n\n")
    rest = task_fields.split_structured_fields(note)[-1]
    header_count = len(paragraphs) - len(rest.split("\n\n")) if rest else len(paragraphs)
    return "\n\n".join(paragraphs[:header_count] + [ai_note] + paragraphs[header_count:])


def _refresh_ai_colours(
    provider, doc_ref: str, by_id: dict, yellow_code: int, target_id: str,
    *, note_written: bool = False, unblocked_ids: Optional[Set[str]] = None,
) -> None:
    """Keep yellow aligned with one AI response: the target node and its task
    ancestors, up to but not including the containing bucket and the document
    root. No other node changes colour, so a human's yellow elsewhere on the
    board and a checked task in Done are never touched.

    A node on that chain is blocked when it is open and its own AI status is
    ``blocked``, or when it has an open descendant that is blocked. A
    descendant off the chain also counts as blocked while it is yellow, since
    its colour is not this response's to change. Yellow is added to a blocked
    chain node. It is removed only where this response unblocked the work:
    from the target when a note was written to it, and from an ancestor when
    the target was blocked before the response or the ancestor itself was
    resumed from ``AI: Blocked`` (``unblocked_ids``).
    """
    unblocked_ids = set(unblocked_ids or ())
    parent_ids = {
        child_id: parent_id
        for parent_id, parent in by_id.items()
        for child_id in parent.children
        if child_id in by_id
    }
    chain = []
    node_id = target_id
    while node_id in by_id:
        parent_id = parent_ids.get(node_id)
        # The containing bucket has the document root as its parent; the root
        # has no parent. Neither is a task, so the chain stops below them.
        if parent_id is None or parent_ids.get(parent_id) is None:
            break
        chain.append(node_id)
        node_id = parent_id
    chain_ids = set(chain)

    def blocked(node_id: str) -> bool:
        node = by_id[node_id]
        if getattr(node, "checked", False):
            return False
        if node_id not in chain_ids and node.color == yellow_code:
            return True
        return _node_ai_status(node) == "blocked" or any(
            blocked(child_id) for child_id in node.children if child_id in by_id
        )

    target_was_unblocked = target_id in unblocked_ids
    for node_id in chain:
        node = by_id[node_id]
        if blocked(node_id):
            if node.color != yellow_code:
                provider.edit_node(doc_ref, node_id, color=yellow_code)
                node.color = yellow_code
        elif node.color == yellow_code:
            clear = (
                note_written if node_id == target_id
                else target_was_unblocked or node_id in unblocked_ids
            )
            if clear:
                provider.edit_node(doc_ref, node_id, color=0)
                node.color = 0


def _ai_completed(node, by_id: dict) -> bool:
    return node.checked or _node_ai_status(node) == "completed"


def _candidate_node_id(candidate: dict) -> str:
    """Return the node selected by an AI path/candidate."""
    return candidate["step_id"] if candidate["matched_on"] == "step" else candidate["task_id"]


def _has_incomplete_children(node, by_id: dict) -> bool:
    return any(
        (child := by_id.get(child_id)) is not None and not child.checked
        for child_id in node.children
    )


def _next_incomplete_leaf(
    node, by_id: dict, provider, doc_ref: str, commit: bool, allow_decompose: bool = False,
):
    """Walk one selected subtree depth-first and return its next open leaf.

    An ``AI: Completed`` note marks the whole branch complete. A completed
    branch is never traversed, even if stale or incomplete child nodes remain
    underneath it. A completed leaf with no children is checked before
    traversal continues. The first node without such a completed response is
    returned; callers must respond to that node before considering later
    siblings.
    """
    if node.checked:
        return None
    if _node_ai_status(node) == "completed":
        if node.children:
            return None
        print(f"  {'+ checked' if commit else '[dry-run] would check'} {node.content!r}")
        if commit:
            provider.edit_node(doc_ref, node.id, checked=True)
        node.checked = True
        return None
    for child_id in node.children:
        child = by_id.get(child_id)
        if child is None or child.checked:
            continue
        leaf = _next_incomplete_leaf(child, by_id, provider, doc_ref, commit)
        if leaf is not None:
            return leaf
    if _ai_completed(node, by_id) and not allow_decompose:
        print(f"  {'+ checked' if commit else '[dry-run] would check'} {node.content!r}")
        if commit:
            provider.edit_node(doc_ref, node.id, checked=True)
        node.checked = True
        return None
    return node


def apply_ai_response(
    client: str,
    context: str,
    candidate: dict,
    *,
    note: Optional[str] = None,
    subtasks: Optional[list[str]] = None,
    commit: bool = False,
    signature: Optional[str] = None,
) -> dict:
    """Apply one interactive AI response and return the next action.

    On a provider that supports comments (``supports_comments`` plus
    ``can_comment(node_id)``, for example GitHub Issues), the note is posted
    as a new comment, signed with ``signature`` or the context's
    ``ai_signature``, and the task body is left alone. Every other provider
    gets the note, signed the same way at its end, at the top of the node's
    own note, after any structured header lines such as the due date.

    A first response must add either an ``AI:`` note or one or more subtasks;
    the target remains open so a later sweep can verify the work. On a later
    sweep, a target that already has an ``AI:`` note and no incomplete
    children is checked off immediately. This handles one candidate only so
    callers can re-read the document and move to the next incomplete item.

    An explicit response (``note`` or ``subtasks``) is never dropped: it goes
    to the first open leaf under the target, or to the target itself when
    nothing under it is open, even over an earlier ``AI: Completed`` note,
    and the target is not checked off in the same call. A target that is
    already checked raises ``SystemExit`` before anything is written.
    """
    if note is not None and not note.strip():
        raise ValueError("an AI note cannot be empty")
    if any(not item.strip() for item in (subtasks or [])):
        raise ValueError("AI subtasks cannot be empty")

    provider, provider_cls, doc_ref, color_codes = _connector_for(client, context)
    doc = provider.read_doc(doc_ref)
    by_id = provider.index_nodes(doc["nodes"])
    selected = by_id.get(_candidate_node_id(candidate))
    if selected is None:
        raise SystemExit(f"ERROR: AI candidate node {_candidate_node_id(candidate)!r} no longer exists.")
    given_response = note is not None or bool(subtasks)
    if given_response and selected.checked:
        raise SystemExit(
            f"ERROR: {selected.content!r} is already checked; the given "
            f"{'note' if note is not None else 'subtasks'} was NOT written. "
            "Uncheck the task first to add a response."
        )
    if given_response and not _has_incomplete_children(selected, by_id):
        # An explicit response to an open target with no open children is
        # written to that target, even over an earlier AI: Completed note (e.g. a new AI: Blocked
        # note that supersedes it). Skipping traversal avoids the
        # already-completed shortcut that checks the box and drops the response.
        node = selected
    else:
        # With a response in hand the target itself is never checked off here
        # (allow_decompose), so the response always has somewhere to go.
        node = _next_incomplete_leaf(
            selected, by_id, provider, doc_ref, commit,
            allow_decompose=given_response,
        )
        if node is None and given_response:
            # The target is an AI: Completed branch with stale open children,
            # which traversal never enters: the response goes on the target.
            node = selected
    if node is None:
        return {"action": "checked", "node_id": selected.id, "next": None}

    if note is None and not subtasks:
        return {"action": "needs_response", "node_id": node.id, "next": candidate}

    checkboxes = None
    if subtasks and commit:
        context_config = _context_config(load_client_config(client), context)
        checkboxes = _checkbox_settings(context_config, provider_cls)

    if signature is None:
        # The agent's own environment names it; tasks.json is shared by every
        # agent working the context, so its ai_signature is only the fallback.
        signature = os.environ.get("JEMS_AI_SIGNATURE") or None
    if signature is None:
        signature = _context_config(load_client_config(client), context).get("ai_signature")

    yellow_code = color_codes.get("yellow", 3)
    unblocked_ids: Set[str] = set()
    if note is not None and (_node_ai_status(node) == "blocked" or node.color == yellow_code):
        if _canonical_ai_note(note).split(" - ", 1)[0] != "AI: Blocked":
            unblocked_ids.add(node.id)

    if note is not None:
        ai_note = _canonical_ai_note(note)
        if _comments_on(provider, node.id):
            # A provider with comments keeps the task body as written and
            # records each AI response as its own signed comment.
            comment = _signed(ai_note, signature)
            print(f"  {'+ comment' if commit else '[dry-run] would comment'} {node.content!r}")
            if commit:
                provider.add_comment(doc_ref, node.id, comment)
                node.comments = list(getattr(node, "comments", None) or []) + [comment]
        else:
            new_note = _with_ai_note(node.note, _signed_inline(ai_note, signature))
            print(f"  {'+ note' if commit else '[dry-run] would note'} {node.content!r}")
            if commit:
                provider.edit_node(doc_ref, node.id, note=new_note)
                node.note = new_note

    new_ids = []
    for subtask in reversed(subtasks or []):
        print(f"  {'+ subtask' if commit else '[dry-run] would add subtask'} {subtask!r}")
        if commit:
            new_ids.append(provider.insert_node(
                doc_ref, node.id, subtask,
                checkbox=checkboxes["child_steps"] if checkboxes is not None else True,
                index=0,
            ))

    if commit:
        parent_ids = {
            child_id: parent.id
            for parent in by_id.values()
            for child_id in parent.children
            if child_id in by_id
        }
        ancestor_id = parent_ids.get(node.id)
        while ancestor_id is not None:
            ancestor = by_id[ancestor_id]
            if _node_ai_status(ancestor) == "blocked":
                if _node_ai_status_from_comment(ancestor) and _comments_on(provider, ancestor.id):
                    resumed = _signed(_replace_ai_status(
                        _strip_signature(_latest_ai_comment(ancestor)), "AI: In Progress",
                    ), signature)
                    provider.add_comment(doc_ref, ancestor.id, resumed)
                    ancestor.comments = list(ancestor.comments) + [resumed]
                else:
                    ancestor.note = _replace_ai_status(ancestor.note, "AI: In Progress")
                    provider.edit_node(doc_ref, ancestor.id, note=ancestor.note)
                unblocked_ids.add(ancestor.id)
            ancestor_id = parent_ids.get(ancestor_id)
        _refresh_ai_colours(
            provider, doc_ref, by_id, yellow_code, node.id,
            note_written=note is not None, unblocked_ids=unblocked_ids,
        )

    return {
        "action": "updated",
        "node_id": node.id,
        "subtask_ids": new_ids,
        "next": candidate,
    }


def _parse_custom_field_args(pairs: List[str]) -> Dict[str, str]:
    """`["crew=A", "bucket_count=12"]` -> `{"crew": "A", "bucket_count": "12"}`
    for the CLI's own repeatable `--custom-field KEY=VALUE` flag. Raises
    a clear SystemExit for a malformed pair rather than silently dropping
    it - same "fail loud" posture compose_task_line() already takes for
    an unknown priority name."""
    fields: Dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"ERROR: --custom-field must be KEY=VALUE, got {pair!r}.")
        fields[key.strip()] = value
    return fields


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    add_p = sub.add_parser("add", help="add a new task (or, with --parent, a subtask) to a client's context")
    add_p.add_argument("content")
    add_p.add_argument("--client", required=True)
    add_p.add_argument("--context", required=True)
    add_p.add_argument("--bucket")
    add_p.add_argument("--notes", default="")
    add_p.add_argument("--due", help="YYYY-MM-DD")
    add_p.add_argument("--priority", choices=list(task_fields.PRIORITY_EMOJI))
    add_p.add_argument("--tag")
    add_p.add_argument("--parent", help="an existing task's own id (from list/add's output) - adds this as its SUBTASK instead of a new top-level task")
    add_p.add_argument("--start", help="ISO datetime the task was/is started")
    add_p.add_argument("--end", help="ISO datetime the task was/is finished")
    add_p.add_argument(
        "--custom-field", dest="custom_fields", action="append", default=[], metavar="KEY=VALUE",
        help="repeatable - a per-client custom field, e.g. --custom-field bucket_count=12",
    )
    add_p.add_argument(
        "--attachment", dest="attachments", action="append", default=[], metavar="REFERENCE",
        help="repeatable - a #files reference (whatever files.upload_file returned)",
    )

    list_p = sub.add_parser("list", help="list tasks in a client's context")
    list_p.add_argument("--client", required=True)
    list_p.add_argument("--context", required=True)
    list_p.add_argument("--bucket")

    update_p = sub.add_parser("update", help="update an existing task's fields")
    update_p.add_argument("--client", required=True)
    update_p.add_argument("--context", required=True)
    update_p.add_argument("--task-id", required=True, dest="task_id")
    update_p.add_argument("--title")
    update_p.add_argument("--notes")
    update_p.add_argument("--due", help="YYYY-MM-DD")
    update_p.add_argument("--priority", choices=list(task_fields.PRIORITY_EMOJI))
    check_group = update_p.add_mutually_exclusive_group()
    check_group.add_argument("--check", action="store_true")
    check_group.add_argument("--uncheck", action="store_true")
    update_p.add_argument("--start", help="ISO datetime the task was/is started")
    update_p.add_argument("--end", help="ISO datetime the task was/is finished")
    update_p.add_argument(
        "--custom-field", dest="custom_fields", action="append", default=[], metavar="KEY=VALUE",
        help="repeatable - REPLACES the whole custom-fields set when given at all",
    )
    update_p.add_argument(
        "--attachment", dest="attachments", action="append", default=[], metavar="REFERENCE",
        help="repeatable - REPLACES the whole attachment list when given at all",
    )

    delete_p = sub.add_parser("delete", help="delete an existing task (and its whole subtree)")
    delete_p.add_argument("--client", required=True)
    delete_p.add_argument("--context", required=True)
    delete_p.add_argument("--task-id", required=True, dest="task_id")

    scan_p = sub.add_parser("scan", help="regex-scan every task's note for a pattern")
    scan_p.add_argument("--client", required=True)
    scan_p.add_argument("--context", required=True)
    scan_p.add_argument("--pattern", required=True)
    scan_p.add_argument("--bucket")

    migrate_links_p = sub.add_parser(
        "migrate-message-links",
        help="replace legacy [msg:<id>] task-note markers with Outlook deeplinks",
    )
    migrate_links_p.add_argument("--client", required=True)
    migrate_links_p.add_argument("--context", required=True)
    migrate_links_p.add_argument("--commit", action="store_true",
                                 help="actually write changes (default: dry-run)")

    sweep_p = sub.add_parser("sweep", help="bucket counts, recurring templates, move tasks, stale-Done cleanup")
    sweep_p.add_argument("--client", required=True)
    sweep_p.add_argument("--context", required=True)
    sweep_p.add_argument("--commit", action="store_true", help="actually write changes (default: dry-run)")

    run_auto_p = sub.add_parser(
        "run-auto",
        help="act on each auto-colored step (task to be addressed/handled by sweep - "
             "orange in kanban.json): dispatch a vetted [action:tool.name] tag, or run an "
             "untagged note as a literal shell command (deliberately separate from sweep - "
             "never auto-run by it)",
    )
    run_auto_p.add_argument("--client", required=True)
    run_auto_p.add_argument("--context", required=True)
    run_auto_p.add_argument(
        "--commit", action="store_true",
        help="actually invoke (default: dry-run); credentials must already be in the environment",
    )

    translate_auto_p = sub.add_parser(
        "translate-auto",
        help="render a #tool action -flags note (an auto-colored, untagged step) into this "
             "client's own platform-specific command, appended as a new note line - never "
             "runs it (that's a later run-auto pass) - deliberately separate from run-auto",
    )
    translate_auto_p.add_argument("--client", required=True)
    translate_auto_p.add_argument("--context", required=True)
    translate_auto_p.add_argument("--commit", action="store_true", help="actually write (default: dry-run)")

    session_sweep_p = sub.add_parser(
        "session-sweep",
        help="inspect session-tagged (#agent) work, or apply one AI note/subtask response sequentially",
    )
    session_sweep_p.add_argument("--client", required=True)
    session_sweep_p.add_argument("--context", required=True)
    session_sweep_p.add_argument(
        "--path", help="task ID or name, optionally followed by repeated ` > task ID or name` segments",
    )
    session_sweep_p.add_argument("--note", help="AI response text; an `AI:` prefix is added when omitted")
    session_sweep_p.add_argument(
        "--sign", dest="signature",
        help="agent name to sign an AI note or comment with, as a trailing '\u2014 <name>' line; the 'AI:' prefix is separate (default: the context's ai_signature)",
    )
    session_sweep_p.add_argument(
        "--subtask", action="append", default=[],
        help="subtask to add to the selected item; may be repeated",
    )
    session_sweep_p.add_argument(
        "--commit", action="store_true",
        help="write the response, or check an already-resolved AI item",
    )

    template_list_p = sub.add_parser(
        "template-list", help="list every saved JSON task template for a client (Phase C6, read-only)",
    )
    template_list_p.add_argument("--client", required=True)

    template_show_p = sub.add_parser(
        "template-show", help="show one saved JSON task template's raw definition (read-only)",
    )
    template_show_p.add_argument("--client", required=True)
    template_show_p.add_argument("--template-id", required=True, dest="template_id")

    template_save_p = sub.add_parser(
        "template-save",
        help="save a JSON template file into a client's own template store (create/update)",
    )
    template_save_p.add_argument("--client", required=True)
    template_save_p.add_argument("--template-id", required=True, dest="template_id")
    template_save_p.add_argument("--file", required=True, dest="file_path", help="path to the JSON template file")
    template_save_p.add_argument("--commit", action="store_true", help="actually save (default: dry-run)")

    template_delete_p = sub.add_parser(
        "template-delete", help="delete a saved JSON task template",
    )
    template_delete_p.add_argument("--client", required=True)
    template_delete_p.add_argument("--template-id", required=True, dest="template_id")
    template_delete_p.add_argument("--commit", action="store_true", help="actually delete (default: dry-run)")

    template_instantiate_p = sub.add_parser(
        "template-instantiate",
        help="materialize a saved JSON task template into a real bucket, via the existing "
             "copy_subtree() - no new copy engine",
    )
    template_instantiate_p.add_argument("--client", required=True)
    template_instantiate_p.add_argument("--context", required=True)
    template_instantiate_p.add_argument("--template-id", required=True, dest="template_id")
    template_instantiate_p.add_argument("--bucket", required=True)
    template_instantiate_p.add_argument("--commit", action="store_true", help="actually write (default: dry-run)")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "add":
            add_task(
                args.client, args.context, args.content, note=args.notes, bucket=args.bucket,
                tag=args.tag, due=args.due, priority=args.priority, parent=args.parent,
                start=args.start, end=args.end,
                custom_fields=_parse_custom_field_args(args.custom_fields) or None,
                attachments=args.attachments or None,
            )
        elif args.cmd == "list":
            list_tasks(args.client, args.context, bucket=args.bucket)
        elif args.cmd == "update":
            mark_checked = True if args.check else (False if args.uncheck else None)
            update_task(
                args.client, args.context, args.task_id,
                title=args.title, notes=args.notes, due=args.due, priority=args.priority,
                mark_checked=mark_checked, start=args.start, end=args.end,
                custom_fields=_parse_custom_field_args(args.custom_fields) or None,
                attachments=args.attachments or None,
            )
        elif args.cmd == "delete":
            delete_task(args.client, args.context, args.task_id)
        elif args.cmd == "scan":
            matches = scan_notes(args.client, args.context, args.pattern, bucket=args.bucket)
            for m in matches:
                print(f"  {m.node_id}: {m.content!r} matched {m.match!r}")
            if not matches:
                print("  (no matches)")
        elif args.cmd == "migrate-message-links":
            count = migrate_message_links(args.client, args.context, commit=args.commit)
            print(f"{count} task note(s) {'updated' if args.commit else 'would be updated'}.")
            if not args.commit:
                print("(dry-run - pass --commit to actually write)")
        elif args.cmd == "sweep":
            result = sweep_context(args.client, args.context, commit=args.commit)
            print(f"\n{result}")
            if not args.commit:
                print("(dry-run - pass --commit to actually write)")
        elif args.cmd == "run-auto":
            result = run_auto(args.client, args.context, commit=args.commit)
            print(f"\n{result}")
            if not args.commit:
                print("(dry-run - pass --commit to actually invoke)")
        elif args.cmd == "translate-auto":
            result = translate_auto(args.client, args.context, commit=args.commit)
            print(f"\n{result}")
            if not args.commit:
                print("(dry-run - pass --commit to actually write)")
        elif args.cmd == "session-sweep":
            matches = session_sweep(args.client, args.context, path=args.path)
            if args.note is not None or args.subtask or args.commit:
                if not matches:
                    print("  (no incomplete session-tagged items)")
                else:
                    result = apply_ai_response(
                        args.client, args.context, matches[0],
                        note=args.note, subtasks=args.subtask, commit=args.commit,
                        signature=args.signature,
                    )
                    print(f"  action: {result['action']}")
            else:
                for c in matches:
                    if c["matched_on"] == "task":
                        print(f"  [{c['bucket']}] {c['task_id']}: {c['task_content']!r}")
                    else:
                        print(f"  [{c['bucket']}] {c['step_id']} (under {c['task_content']!r}): {c['step_content']!r}")
                if not matches:
                    print("  (no session-tagged items)")
        elif args.cmd == "template-list":
            ids = list_templates(args.client)
            for tid in ids:
                print(f"  {tid}")
            if not ids:
                print("  (no saved templates)")
        elif args.cmd == "template-show":
            print(json.dumps(show_template(args.client, args.template_id), indent=2, ensure_ascii=False))
        elif args.cmd == "template-save":
            data = save_template(args.client, args.template_id, args.file_path, commit=args.commit)
            print(f"\n{json.dumps(data, indent=2, ensure_ascii=False)}")
            if not args.commit:
                print("(dry-run - pass --commit to actually save)")
        elif args.cmd == "template-delete":
            delete_template(args.client, args.template_id, commit=args.commit)
            if not args.commit:
                print("(dry-run - pass --commit to actually delete)")
        elif args.cmd == "template-instantiate":
            result = instantiate_template(
                args.client, args.context, args.template_id, args.bucket, commit=args.commit,
            )
            if args.commit:
                print(f"\n  new task id: {result}")
            else:
                print("\n(dry-run - pass --commit to actually write)")
    except connector_loader.ConnectorError as e:
        print(f"Connector setup error: {e}")
        return 1
    except Exception as e:
        # Whichever connector this context uses raises its own exception
        # shape (DynalistError, markdown's ValueError/OSError, a
        # future connector's own type) - cli.py itself doesn't import any
        # one connector's error class anymore (provider-agnostic), so this
        # stays a genuine catch-all rather than hardcoding Dynalist's own
        # type the way it used to. Still a clean one-line message + exit
        # 1, not a bare traceback.
        print(f"{type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
