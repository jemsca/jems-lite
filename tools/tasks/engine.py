
from __future__ import annotations

import re
import sys
import shlex
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Tuple

import task_fields
import template_conditions

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))
from shared.config import connector_loader  # noqa: E402
from shared.config import command_template_loader  # noqa: E402

_PROVIDERS_ROOT = Path(__file__).resolve().parent / "providers"
DynalistClient, _ = connector_loader.load_connector("dynalist", _PROVIDERS_ROOT)
COLOR_CODES = connector_loader.load_connector_colors("dynalist", _PROVIDERS_ROOT)


_BUCKET_COUNT_RE = re.compile(r"\s*\(\d+\)\s*$")
_RECURRING_DATE_RE = re.compile(r"!\((\d{4}-\d{2}-\d{2})(?:\s+\d{2}:\d{2})?\)")
_TEMPLATE_DATE_TAG_RE = re.compile(r"\[template-date:([^\]]+)\]")

# -- status derivation --------------------------------------------------

def _color_code(task_system: dict, signal: str, color_codes: dict = COLOR_CODES) -> Optional[int]:
    name = task_system["colors"].get(signal)
    return color_codes.get(name) if name else None


def _is_step_done(node, task_system: dict, color_codes: dict = COLOR_CODES) -> bool:
    done_code = _color_code(task_system, "step_done_not_checked", color_codes)
    return bool(node.checked) or (done_code is not None and node.color == done_code)


def _current_step(task, by_id: dict, task_system: dict, color_codes: dict = COLOR_CODES):
    """First not-yet-done child, in order - steps are assumed sequential."""
    for cid in task.children:
        step = by_id.get(cid)
        if step is not None and not _is_step_done(step, task_system, color_codes):
            return step
    return None


def _find_designated_action_step(task, by_id: dict, pattern: Optional[str]):
    if not pattern:
        return None
    regex = re.compile(pattern, re.IGNORECASE)
    return next(
        (by_id[c] for c in task.children if c in by_id and regex.search(by_id[c].content.strip())),
        None,
    )


def task_status(task, by_id: dict, task_system: dict, color_codes: dict = COLOR_CODES) -> str:
    """"doing"/"waiting"/"done" for one task - derived from step state on
    every call, never stored as its own field. Direct generalization of
    source workflow's `_task_status_bucket`."""
    if task.checked:
        return "done"
    children = [by_id[c] for c in task.children if c in by_id]
    if not children:
        return "doing"
    if all(_is_step_done(c, task_system, color_codes) for c in children):
        return "done"

    rules = task_system["status_rules"]
    pattern = rules.get("designated_action_step", {}).get("pattern")
    action_step = _find_designated_action_step(task, by_id, pattern)
    if action_step is not None and _is_step_done(action_step, task_system, color_codes):
        return "waiting"

    blocked_code = _color_code(task_system, "blocked_on_external_answer", color_codes)
    current = _current_step(task, by_id, task_system, color_codes)
    if current is not None and blocked_code is not None and current.color == blocked_code:
        return "waiting"

    return "doing"


# -- move tasks (reconcile) ----------------------------------------------

def _clear_resolved_blocked_colors(
    dynalist, file_id: str, by_id: dict, task, task_system: dict, commit: bool, color_codes: dict
) -> None:
    """A step resolved by hand (checked) but still colored "blocked" - tidy
    it up so a resolved step doesn't sit there looking blocked."""
    blocked_code = _color_code(task_system, "blocked_on_external_answer", color_codes)
    if blocked_code is None:
        return
    for cid in task.children:
        step = by_id.get(cid)
        if step is None or step.color != blocked_code or not step.checked:
            continue
        print(f"    clear blocked-color (resolved): {step.content!r}")
        if commit:
            dynalist.edit_node(file_id, step.id, color=0)
        step.color = 0


def _movement_index(task_system: dict, key: str, default: str) -> int:
    """The `move_node` index for a moved task: 0 for `"start"` (the top of
    the target bucket), -1 for `"end"` (its bottom). Read from the task
    system's `movement` block, which a context may override in tasks.json.
    Both default to `"start"`: a task moved into Done goes to the top of
    Done unless the board sets `done_items_go_to: "end"`."""
    where = (task_system.get("movement") or {}).get(key, default)
    if where not in ("start", "end"):
        raise ValueError(f"movement.{key} must be 'start' or 'end', not {where!r}")
    return 0 if where == "start" else -1


def _find_bucket_by_base_title(by_id: dict, root_id: str, title: str):
    """A top-level bucket by title, ignoring its auto-count suffix ("To Do (14)")."""
    for cid in by_id[root_id].children:
        node = by_id.get(cid)
        if node is not None and _BUCKET_COUNT_RE.sub("", node.content).strip() == title:
            return node
    return None


def reconcile(
    dynalist, file_id: str, task_system: dict, status_buckets: dict, commit: bool = False,
    client_cls: type = DynalistClient, color_codes: dict = COLOR_CODES,
    on_task_done: Optional[Callable[[str, str], None]] = None,
    done_only_buckets: Optional[list] = None,
) -> dict:
    """Scans every "doing"/"waiting"-mapped bucket this context has, recomputes each task's real status, and either moves it (the default, `movement.mode` absent or "move" - today's only behaviour) or, for a task system with `movement.mode: "in_place"`, flags the new status as a colour on the task itself (via `task_system["status_colors"]`) without relocating it - for a task system that doesn't physically move tasks between buckets at all (e.g."""
    # A provider whose ids are positions (markdown: `item::<Section>::<i>`)
    # shifts sibling ids on every move, so after each committed move the
    # document is re-read and scanned again; a moved task is not moved twice,
    # since its new bucket already matches its status (or is not scanned).
    positional_ids = getattr(dynalist, "ids_shift_on_move", False) is True
    moved = {"doing": 0, "waiting": 0, "done": 0}

    def scan_once() -> bool:
        """One pass over the buckets. True when a committed move made the
        rest of this pass's ids stale and the scan must restart."""
        doc = dynalist.read_doc(file_id)
        by_id = dynalist.index_nodes(doc["nodes"])
        root_id = doc["nodes"][0]["id"]

        bucket_nodes = {}
        for role, title in status_buckets.items():
            node = client_cls.find_child_by_content(by_id, root_id, title)
            if node is not None:
                bucket_nodes[role] = node

        pattern = task_system["status_rules"].get("designated_action_step", {}).get("pattern")
        in_place = task_system.get("movement", {}).get("mode") == "in_place"
        status_colors = task_system.get("status_colors", {})
        auto_code = _color_code(task_system, "vetted_for_unattended_automation", color_codes)
        done_index = _movement_index(task_system, "done_items_go_to", "start")
        active_index = _movement_index(task_system, "active_items_go_to", "start")

        # (role, bucket, label): `role` drives the move rules, `label` names
        # the real source bucket in the output ("to do -> done", not "inbox").
        scan_buckets = [(role, bucket_nodes.get(role), role) for role in ("doing", "waiting")]
        inbox = client_cls.find_child_by_content(by_id, root_id, "Inbox")
        if inbox is not None:
            scan_buckets.append(("inbox", inbox, "inbox"))
        for title in done_only_buckets or []:
            extra = _find_bucket_by_base_title(by_id, root_id, title)
            if extra is not None:
                # same rule as Inbox: only a done task moves
                scan_buckets.append(("inbox", extra, str(title).strip().lower()))

        for role, bucket, label in scan_buckets:
            if bucket is None:
                continue
            for task_id in list(bucket.children):
                task = by_id.get(task_id)
                if task is None:
                    continue

                _clear_resolved_blocked_colors(dynalist, file_id, by_id, task, task_system, commit, color_codes)

                status = task_status(task, by_id, task_system, color_codes)
                if role == "inbox" and status != "done":
                    continue
                if status == role:
                    continue
                # A single-node task (no steps) is only ever moved once checked -
                # its placement otherwise can't be inferred, same as source workflow.
                if status != "done" and not task.children:
                    continue
                # Moving OUT of "waiting" back to "doing" needs real evidence -
                # see this function's own docstring for the two conditions.
                if role == "waiting" and status == "doing":
                    action_step = _find_designated_action_step(task, by_id, pattern)
                    current = _current_step(task, by_id, task_system, color_codes)
                    current_is_ready_auto = (
                        current is not None and auto_code is not None and current.color == auto_code
                    )
                    if action_step is None and not current_is_ready_auto:
                        continue

                if in_place:
                    color_name = status_colors.get(status, "none")
                    color_code = color_codes.get(color_name, 0)
                    verb = "+" if commit else "[dry-run] would"
                    print(f"  {verb} flag {task.content!r}: {label} -> {status} (colour={color_name!r})")
                    if commit:
                        dynalist.edit_node(file_id, task.id, color=color_code)
                        if status == "done" and on_task_done is not None:
                            on_task_done(task.content, task.note or "")
                    moved[status] += 1
                    continue

                target = bucket_nodes.get(status)
                if target is None:
                    print(f"  ! {task.content!r}: status is {status!r} but this context has no bucket for it - left in place")
                    continue

                verb = "+" if commit else "[dry-run] would"
                print(f"  {verb} move {task.content!r}: {label} -> {status}")
                if commit:
                    index = done_index if status == "done" else active_index
                    dynalist.move_node(file_id, task.id, target.id, index=index)
                    if status == "done" and on_task_done is not None:
                        on_task_done(task.content, task.note or "")
                moved[status] += 1
                if commit and positional_ids:
                    return True
        return False

    while scan_once():
        pass
    return moved


# -- sweep: bucket auto-counts -------------------------------------------

def update_bucket_counts(dynalist, file_id: str, task_system: dict, commit: bool = False) -> int:
    """Stamps every top-level bucket (except ones excluded by the task
    system) with a running count of its own incomplete direct-child tasks.
    Direct generalization of source workflow's `update_bucket_counts`.
    Skipped on a provider whose `supports_bucket_rename` is False (a
    GitHub Issues bucket label, which must keep its configured name).
    Markdown renames its section headings and keeps ids free of the count."""
    if not getattr(dynalist, "supports_bucket_rename", True):
        print("  (skipped: this provider cannot rename buckets)")
        return 0
    exclude = set(task_system["housekeeping"]["bucket_auto_counts"].get("exclude_buckets", []))
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    root = by_id[root_id]

    changed = 0
    for cid in root.children:
        bucket = by_id.get(cid)
        if bucket is None:
            continue
        base_title = _BUCKET_COUNT_RE.sub("", bucket.content).strip()
        if base_title in exclude:
            continue
        count = sum(1 for c in bucket.children if c in by_id and not by_id[c].checked)
        new_content = f"{base_title} ({count})"
        if new_content == bucket.content:
            continue
        verb = "+" if commit else "[dry-run] would"
        print(f"  {verb} update bucket count: {bucket.content!r} -> {new_content!r}")
        if commit:
            dynalist.edit_node(file_id, bucket.id, content=new_content)
        changed += 1
    return changed


# -- recurring templates: copy, never move -------------------------------

def _dated_recurring_tasks(by_id: dict, recurring_id: str, client_cls: type):
    for node in client_cls.walk_descendants(by_id, recurring_id):
        m = _RECURRING_DATE_RE.search(node.note or "")
        if m:
            yield node, date.fromisoformat(m.group(1))


def copy_subtree(
    dynalist, file_id: str, by_id: dict, node, target_parent_id: str, index: int = 0,
    checkboxes: Optional[dict] = None, top_level: bool = True,
) -> str:
    """Recursively re-creates `node` (and its whole subtree) under
    `target_parent_id`, via `dynalist.insert_node(file_id, ...)` - despite
    the parameter names (kept from this function's original single-document
    use below), `by_id`/`node` only ever get READ and `dynalist`/`file_id`
    only ever get WRITTEN to, so source and target can already be two
    different documents (even two different connector instances) without
    any change here - confirmed by `migrate/snapshot_import.py`, the second
    real caller that promoted this from `_copy_subtree` (module-private,
    single-document only in practice) to this public, cross-document name.
    Color is passed straight through as `node.color`'s raw int - correct
    only when source and target share the same numeric color scheme (true
    for every real connector today, see connectors/*/colors.py); a caller
    copying between two providers that DON'T share codes needs to translate
    `by_id`'s colors (name-based, via each provider's own COLOR_CODES)
    before calling this, not after. Carries `checked` through as-is and
    preserves source checkboxes unless a context's `checkboxes` settings
    override the copied top-level task and child steps. Snapshot migrations
    omit that option to preserve the source shape exactly."""
    checkbox = node.checkbox
    if checkboxes is not None:
        checkbox_key = "parent_tasks" if top_level else "child_steps"
        checkbox = checkboxes.get(checkbox_key, checkbox)
    new_id = dynalist.insert_node(
        file_id, target_parent_id, node.content, note=node.note or "", index=index,
        checkbox=checkbox, checked=node.checked, color=node.color or 0,
    )
    for i, cid in enumerate(node.children):
        child = by_id.get(cid)
        if child is not None:
            copy_subtree(
                dynalist, file_id, by_id, child, new_id, index=i,
                checkboxes=checkboxes, top_level=False,
            )
    return new_id


def copy_recurring_dated_tasks(
    dynalist, file_id: str, status_buckets: dict, lead_days: int = 7, commit: bool = False,
    today: Optional[date] = None, client_cls: type = DynalistClient, platform: Optional[str] = None,
    recurring_bucket: Optional[str] = "Recurring", checkboxes: Optional[dict] = None,
) -> int:
    """Any dated node (`!(YYYY-MM-DD)` in its note) anywhere under the configured recurring bucket gets COPIED - original left in place, reusable next cycle - into the "doing" bucket once its date is within `lead_days`."""
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    if not recurring_bucket:
        return 0
    recurring = client_cls.find_child_by_content(by_id, root_id, recurring_bucket)
    doing_title = status_buckets.get("doing")
    doing = client_cls.find_child_by_content(by_id, root_id, doing_title) if doing_title else None
    if recurring is None or doing is None:
        return 0

    today = today or date.today()
    already_tagged = set()
    for n in by_id.values():
        m = _TEMPLATE_DATE_TAG_RE.search(n.note or "")
        if m:
            already_tagged.add((n.content, m.group(1)))

    copied = 0
    for node, due in _dated_recurring_tasks(by_id, recurring.id, client_cls):
        days_until_due = (due - today).days
        if days_until_due < 0 or days_until_due > lead_days:
            continue
        if (node.content, due.isoformat()) in already_tagged:
            continue
        verb = "+" if commit else "[dry-run] would"
        print(f"  {verb} copy dated template to {doing_title!r} (due {due.isoformat()}): {node.content!r}")
        if commit:
            new_id = copy_subtree(
                dynalist, file_id, by_id, node, doing.id, index=0, checkboxes=checkboxes,
            )
            tagged_note = f"{node.note}\n[template-date:{due.isoformat()}]".strip()
            dynalist.edit_node(file_id, new_id, note=tagged_note)
            if platform:
                # Re-read to discover the copy's own freshly-assigned step
                # ids (copy_subtree only returns the top-level id) -
                # translate_auto_command_notes() does its own read too, a
                # possible future optimization, not a correctness issue.
                fresh_by_id = dynalist.index_nodes(dynalist.read_doc(file_id)["nodes"])
                new_task = fresh_by_id.get(new_id)
                if new_task is not None:
                    translate_auto_command_notes(dynalist, file_id, new_task.children, platform, commit=True)
        copied += 1
    return copied


def find_recurring_template(by_id: dict, recurring_bucket_id: str, tag: str,
                             client_cls: type = DynalistClient):
    """A node under the Recurring bucket whose own content contains `tag` (e.g."""
    recurring = by_id.get(recurring_bucket_id)
    if recurring is None:
        return None
    for child_id in recurring.children:
        node = by_id.get(child_id)
        if node is not None and tag in (node.content or ""):
            return node
    for node in client_cls.walk_descendants(by_id, recurring_bucket_id):
        if tag in (node.content or ""):
            return node
    return None


def copy_recurring_template(
    dynalist, file_id: str, by_id: dict, recurring_bucket_id: str, tag: str,
    target_parent_id: str, index: int = 0, client_cls: type = DynalistClient,
    checkboxes: Optional[dict] = None, root_is_child: bool = False,
) -> Optional[str]:
    """Copies a TAG-triggered template LIVE from the Recurring bucket - the
    on-demand counterpart to `copy_recurring_dated_tasks()` above (which
    fires on a DATE marker during a periodic sweep pass). This one fires
    on a TAG, called directly by a synthesizer that classified a case
    needing that template. For a synthesizer that owns the destination
    task already, use `copy_recurring_template_steps()` instead.

    Reuses `copy_subtree()` for the actual copy (title/note/color/
    checkbox/children, verbatim, any depth) rather than re-deriving a
    second tree-copy - the same "duplicate a template-shaped subtree"
    operation `copy_recurring_dated_tasks()` already does, just triggered
    differently. Returns the new task's own top-level id (its children get
    real ids too, from `copy_subtree()`'s own recursion, but a caller
    needing THOSE has to re-read the doc - `copy_subtree()` itself only
    ever returns the top-level id, same limitation already documented
    there). `None` (no copy made) when `find_recurring_template()` finds
    no match - propagated straight through, not re-decided here."""
    template = find_recurring_template(by_id, recurring_bucket_id, tag, client_cls=client_cls)
    if template is None:
        return None
    return copy_subtree(
        dynalist, file_id, by_id, template, target_parent_id, index=index,
        checkboxes=checkboxes, top_level=not root_is_child,
    )


def copy_recurring_template_steps(
    dynalist, file_id: str, by_id: dict, recurring_bucket_id: str, tag: str,
    target_parent_id: str, index: int = 0, client_cls: type = DynalistClient,
    checkboxes: Optional[dict] = None,
) -> Optional[list[str]]:
    """Copies a live template's direct steps under an already-created task.

    Unlike `copy_recurring_template()`, this does not copy the template root:
    the receiving tool owns the task title, note, and placement, and needs
    only the reusable step subtree. `None` means no matching template;
    an empty list means a matching template exists but has no steps.
    """
    template = find_recurring_template(by_id, recurring_bucket_id, tag, client_cls=client_cls)
    if template is None:
        return None
    source_steps = []
    for step_id in template.children:
        step = by_id.get(step_id)
        if step is None:
            raise RuntimeError(
                f"template {template.id!r} references missing step {step_id!r}"
            )
        source_steps.append(step)

    pending = list(source_steps)
    visited = set()
    while pending:
        node = pending.pop()
        if node.id in visited:
            raise RuntimeError(
                f"template {template.id!r} contains a repeated or cyclic node {node.id!r}"
            )
        visited.add(node.id)
        for child_id in node.children:
            child = by_id.get(child_id)
            if child is None:
                raise RuntimeError(
                    f"template step {node.id!r} references missing child {child_id!r}"
                )
            pending.append(child)

    copied_ids = []
    for step_index, step in enumerate(source_steps):
        copied_ids.append(
            copy_subtree(
                dynalist, file_id, by_id, step, target_parent_id, index=index + step_index,
                checkboxes=checkboxes, top_level=False,
            )
        )
    return copied_ids


class UnresolvedBranchError(Exception):
    """Raised by `resolve_template_conditions()` when a `[Field Name]`
    branch node has no child matching the real case value AND no
    `"Other"` fallback child - a genuine, undecidable gap (the board's own
    author never anticipated this case), not "config not there yet" the
    way `find_recurring_template()`'s own `None`-for-missing-tag is. A
    synthesizer catches this and decides what "flag for a human" means
    for its own task-creation flow (e.g. leave the branch node in place,
    unresolved, with a note) - this function refuses to guess."""

    def __init__(self, field: str, value: Optional[str], node_id: str):
        self.field = field
        self.value = value
        self.node_id = node_id
        super().__init__(
            f"no case matches {field}={value!r} on branch node {node_id!r}, and no {template_conditions.FALLBACK_LABEL!r} fallback exists"
        )


def _find_parent(by_id: dict, node_id: str) -> Optional[str]:
    for candidate_id, candidate in by_id.items():
        if node_id in candidate.children:
            return candidate_id
    return None


def resolve_template_conditions(
    dynalist, file_id: str, root_id: str, case_values: dict, client_cls: type = DynalistClient,
) -> None:
    """Mutates a JUST-COPIED template subtree (rooted at `root_id`, e.g."""
    normalized_values = {k.strip().lower(): v for k, v in case_values.items()}
    known_values = list(case_values.values())

    def _resolve(node_id: str) -> None:
        doc = dynalist.read_doc(file_id)
        by_id = client_cls.index_nodes(doc["nodes"])
        node = by_id.get(node_id)
        if node is None:
            return

        field = template_conditions.parse_branch_field(node.content)
        if field is not None:
            value = normalized_values.get(field)
            matched_child_id = None
            fallback_child_id = None
            for child_id in node.children:
                child = by_id.get(child_id)
                if child is None:
                    continue
                if template_conditions.is_fallback_case(child.content):
                    fallback_child_id = child_id
                elif value is not None and template_conditions.case_matches(child.content, value):
                    matched_child_id = child_id
            chosen_id = matched_child_id or fallback_child_id
            if chosen_id is None:
                raise UnresolvedBranchError(field, value, node_id)
            parent_id = _find_parent(by_id, node_id)
            index_in_parent = by_id[parent_id].children.index(node_id)
            dynalist.move_node(file_id, chosen_id, parent_id, index=index_in_parent)
            dynalist.delete_node(file_id, node_id)
            _resolve(chosen_id)
            return

        base_content, tokens = template_conditions.parse_inline_qualifier(node.content)
        if tokens is not None:
            if not template_conditions.qualifier_matches(tokens, known_values):
                dynalist.delete_node(file_id, node_id)
                return
            if base_content != node.content:
                dynalist.edit_node(file_id, node_id, content=base_content)

        for child_id in list(node.children):
            _resolve(child_id)

    _resolve(root_id)


# -- Done archival: file unsorted items, generalized by scheme --------------

_YEAR_RE = re.compile(r"^\d{4}$")
_MONTH_ABBRS = {"Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"}
_SEASON_NAMES = {"Winter", "Spring", "Summer", "Fall"}
_SEASON_BY_MONTH = {
    12: "Winter", 1: "Winter", 2: "Winter",
    3: "Spring", 4: "Spring", 5: "Spring",
    6: "Summer", 7: "Summer", 8: "Summer",
    9: "Fall", 10: "Fall", 11: "Fall",
}


def _looks_like_archive_bucket(content: str, scheme: str) -> bool:
    """True if `content` looks like a bucket THIS scheme would itself create (a bare year, or a bare month/season under the schemes that use one) - i.e."""
    content = (content or "").strip()
    if _YEAR_RE.match(content):
        return True
    if scheme == "year_month" and content in _MONTH_ABBRS:
        return True
    if scheme == "year_season" and content in _SEASON_NAMES:
        return True
    return False


def _archive_path(modified_ms: int, scheme: str) -> list:
    """[year] or [year, month/season] for a node's own `modified` epoch-ms
    timestamp, per the active scheme. Uses UTC (matching this module's own
    stale-cleanup cutoff convention elsewhere) - a task completed very late
    at night could file under the "wrong" local month; not corrected for,
    flag if this matters."""
    dt = datetime.fromtimestamp(modified_ms / 1000, tz=timezone.utc)
    year = dt.strftime("%Y")
    if scheme == "year_month":
        return [year, dt.strftime("%b")]
    if scheme == "year_season":
        return [year, _SEASON_BY_MONTH[dt.month]]
    if scheme == "flat":
        return []
    raise ValueError(f"unknown done_archive scheme: {scheme!r}")


def _ensure_archive_bucket(dynalist, file_id: str, by_id: dict, parent, title: str, commit: bool, client_cls: type):
    existing = client_cls.find_child_by_content(by_id, parent.id, title)
    if existing is not None:
        return existing
    if commit:
        new_id = dynalist.insert_node(file_id, parent.id, title, checkbox=False)
    else:
        new_id = f"DRY-RUN-{parent.id}-{title}"  # never written; lets a dry-run preview several
        # items destined for the same new bucket without re-"creating" it each time
    # A plain duck-typed stand-in, not client_cls's own Node/DynalistNode -
    # nothing downstream does an isinstance check, only attribute access
    # (content/children), so this works regardless of which provider is live.
    node = types.SimpleNamespace(id=new_id, content=title, children=[])
    by_id[new_id] = node
    parent.children.append(new_id)
    return node


def _item_archive_date_ms(item) -> int:
    """Prefer a `!(YYYY-MM-DD)` date embedded in the item's own CONTENT (daily-note-style clusters, e.g."""
    m = _RECURRING_DATE_RE.search(item.content or "")
    if m:
        dt = datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    return item.modified


def file_unsorted_done_tasks(
    dynalist, file_id: str, status_buckets: dict, done_archive: Optional[dict], commit: bool = False,
    client_cls: type = DynalistClient,
) -> int:
    if not done_archive or done_archive.get("scheme", "flat") == "flat" or not done_archive.get("enabled", True):
        return 0
    scheme = done_archive["scheme"]
    done_title = status_buckets.get("done")
    if not done_title:
        return 0

    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    done = client_cls.find_child_by_content(by_id, root_id, done_title)
    if done is None:
        return 0

    filed = 0
    for item_id in list(done.children):
        item = by_id.get(item_id)
        if item is None or _looks_like_archive_bucket(item.content, scheme):
            continue
        archive_ms = _item_archive_date_ms(item)
        if not archive_ms:
            print(f"  ! {item.content!r}: no date to file by (no embedded !(date), no modified timestamp) - left in place")
            continue
        path_parts = _archive_path(archive_ms, scheme)
        dest = f"{done_title} > " + " > ".join(path_parts)
        verb = "+" if commit else "[dry-run] would"
        print(f"  {verb} file {item.content!r} -> {dest}")
        if commit:
            target = done
            for part in path_parts:
                target = _ensure_archive_bucket(dynalist, file_id, by_id, target, part, commit, client_cls)
            dynalist.move_node(file_id, item.id, target.id)
        filed += 1
    return filed


# -- stale Done cleanup ---------------------------------------------------

def _collect_done_tasks(by_id: dict, node_id: str, scheme: str) -> list:
    node = by_id.get(node_id)
    if node is None:
        return []
    tasks = []
    for cid in node.children:
        child = by_id.get(cid)
        if child is None:
            continue
        if _looks_like_archive_bucket(child.content, scheme):
            tasks.extend(_collect_done_tasks(by_id, cid, scheme))
        else:
            tasks.append(child)
    return tasks


def clear_stale_done_subtasks(
    dynalist, file_id: str, status_buckets: dict, done_archive: Optional[dict] = None,
    stale_days: int = 7, commit: bool = False, now: Optional[datetime] = None,
    client_cls: type = DynalistClient,
) -> int:
    """Once a multistep task has sat in Done past `stale_days`, deletes its
    step trail outright (the completed task line itself is enough of a
    record). "Stale" is measured off the task's own `modified` timestamp -
    the `checked=True` edit that completes a task is the last write that
    node itself gets, so `modified` already means "when completed" with no
    extra bookkeeping. Generalization of source workflow's `clear_stale_done_subtasks`;
    `done_archive` (a context's own config) tells it which nodes under Done
    are archive folders to walk through vs. real items to consider -
    defaults to "flat" (every direct child of Done is a real item) when not
    given, since that's the safe reading for a context with no archive
    scheme configured."""
    done_title = status_buckets.get("done")
    if not done_title:
        return 0
    scheme = (done_archive or {}).get("scheme", "flat")
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    done = client_cls.find_child_by_content(by_id, root_id, done_title)
    if done is None:
        return 0

    now = now or datetime.now(timezone.utc)
    cutoff_ms = int((now - timedelta(days=stale_days)).timestamp() * 1000)

    cleared = 0
    for task in _collect_done_tasks(by_id, done.id, scheme):
        if not task.children or task.modified >= cutoff_ms:
            continue
        verb = "+" if commit else "[dry-run] would"
        print(f"  {verb} clear {len(task.children)} subtask(s) (done more than {stale_days}d ago): {task.content!r}")
        if commit:
            for cid in list(task.children):
                dynalist.delete_node(file_id, cid)
            task.children = []
        cleared += 1
    return cleared


# -- purge marked Done items ----------------------------------------------

_PURGE_DATE_FORMAT = r"(\d{4}-\d{2}-\d{2})"
# A note line such as "AB: Keep", "AI: Keep - CD asked to keep it. — Agent/AB".
_PURGE_KEEP_RE = re.compile(r"^\s*[\w./ -]{1,30}:\s*Keep\b", re.MULTILINE)


def _purge_marker_date(note: str, marker: str):
    """The date on the newest `<marker> YYYY-MM-DD` line in `note`, or None
    when there is none or a Keep line follows it (an objection after the
    item was listed). Returns a `date`."""
    note = note or ""
    matches = list(re.finditer(re.escape(marker) + r"\s+" + _PURGE_DATE_FORMAT, note))
    if not matches:
        return None
    last = max(matches, key=lambda m: m.group(1))
    later_text = note[max(m.end() for m in matches):]
    if _PURGE_KEEP_RE.search(later_text):
        return None
    try:
        return date.fromisoformat(last.group(1))
    except ValueError:
        return None


def purge_marked_done(
    dynalist, file_id: str, status_buckets: dict, done_archive: Optional[dict] = None,
    marker: str = "AI: Purge-ready", after_days: int = 7, commit: bool = False,
    now: Optional[datetime] = None, client_cls: type = DynalistClient,
) -> int:
    """Deletes a Done item, with everything under it, once its note carries
    a `<marker> YYYY-MM-DD` line at least `after_days` old (the date the
    item was listed in a posted "about to be purged" digest). Nothing else
    is ever deleted: an item without the marker, an unchecked item, an item
    with any unchecked descendant, or one whose note has a `<who>: Keep`
    line after its newest marker is left alone. Deciding that an item may
    be purged (how long it has been done, whether its decisions and history
    are recorded elsewhere) is the process that adds the marker, not this
    function. Off unless a task system or context enables
    `housekeeping.purge_marked_done`; git or the provider's own history
    keeps the deleted text.

    Items are deleted last first, so on a provider whose ids are positions
    (markdown) the ids of the items still to delete stay valid."""
    done_title = status_buckets.get("done")
    if not done_title:
        return 0
    scheme = (done_archive or {}).get("scheme", "flat")
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]
    done = client_cls.find_child_by_content(by_id, root_id, done_title)
    if done is None:
        return 0

    today = (now or datetime.now(timezone.utc)).date()
    verb = "+" if commit else "[dry-run] would"
    candidates = []
    for task in _collect_done_tasks(by_id, done.id, scheme):
        listed = _purge_marker_date(getattr(task, "note", ""), marker)
        if listed is None:
            continue
        waited = (today - listed).days
        if waited < after_days:
            print(f"  (listed {listed}, {waited}d ago, purge after {after_days}d): {task.content!r}")
            continue
        if not getattr(task, "checked", False):
            print(f"  ! not purged, unchecked: {task.content!r}")
            continue
        open_steps = [n for n in client_cls.walk_descendants(by_id, task.id)
                      if getattr(n, "checkbox", True) and not getattr(n, "checked", False)]
        if open_steps:
            print(f"  ! not purged, {len(open_steps)} unchecked subtask(s): {task.content!r}")
            continue
        candidates.append(task)

    for task in reversed(candidates):
        print(f"  {verb} purge (listed {_purge_marker_date(task.note, marker)}): {task.content!r}")
        if commit:
            dynalist.delete_node(file_id, task.id)
    return len(candidates)


# -- everything together --------------------------------------------------

_ACTION_TAG_RE = re.compile(r"\[action:([\w-]+)\.([\w-]+)\]")


_AUTO_VOCAB_TOOL_RE = re.compile(r"^#([\w-]+)$")


def _note_paragraphs(note: str) -> Tuple[str, Optional[str]]:
    """(first_line, rest) - a note is split on a BLANK line ("\\n\\n", the
    same paragraph separator `markdown_client.py`'s own
    `_render_item_lines()` uses, not a bare "\\n" - see
    `translate_auto_command_notes()`'s own docstring for the real bug this
    guards against). `first_line` is the first line of the first
    paragraph (where a `#tool action -flags` vocabulary line always
    lives); `rest` is the second paragraph's own text if there is one and
    it's non-empty (where a TRANSLATED command line lives), else None.
    Shared by `find_auto_candidates`, `find_untranslated_auto_vocab_steps`,
    and `translate_auto_command_notes` so all three agree on where a
    vocabulary line ends and a translated command begins."""
    paragraphs = (note or "").split("\n\n", 1)
    first_line = paragraphs[0].splitlines()[0] if paragraphs[0] else ""
    rest = paragraphs[1].strip() if len(paragraphs) > 1 and paragraphs[1].strip() else None
    return first_line, rest


def parse_auto_command_line(line: str) -> Optional[Tuple[str, str, dict]]:
    line = (line or "").strip()
    if not line:
        return None
    try:
        parts = shlex.split(line)
    except ValueError:
        return None  # unbalanced quotes etc - not a valid grammar line
    if len(parts) < 2:
        return None
    m = _AUTO_VOCAB_TOOL_RE.match(parts[0])
    if not m:
        return None
    tool = m.group(1)
    action_name = parts[1]
    rest = parts[2:]
    if len(rest) % 2 != 0:
        return None
    flags = {}
    for i in range(0, len(rest), 2):
        flag_token, value = rest[i], rest[i + 1]
        if not flag_token.startswith("-"):
            return None
        flags[flag_token.lstrip("-").replace("-", "_")] = value
    return tool, action_name, flags


def _scan_current_auto_steps(
    dynalist, file_id: str, task_system: dict, status_buckets: dict,
    client_cls: type = DynalistClient, color_codes: dict = COLOR_CODES,
):
    """Every (task, step) pair, across this context's "doing"/"waiting"
    buckets, where `step` is `task`'s own CURRENT (first not-done) child
    AND is colored for the "auto" role - the raw scan both
    `find_auto_candidates` (classifies by note) and
    `find_untranslated_auto_vocab_steps` (filters by note) build on, so
    the bucket/task/current-step logic lives in exactly one place."""
    auto_code = _color_code(task_system, "vetted_for_unattended_automation", color_codes)
    if auto_code is None:
        return []

    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]

    pairs = []
    for role in ("doing", "waiting"):
        bucket_title = status_buckets.get(role)
        bucket = client_cls.find_child_by_content(by_id, root_id, bucket_title) if bucket_title else None
        if bucket is None:
            continue
        for task_id in bucket.children:
            task = by_id.get(task_id)
            if task is None:
                continue
            step = _current_step(task, by_id, task_system, color_codes)
            if step is None or step.color != auto_code:
                continue
            pairs.append((task, step))
    return pairs


def find_auto_candidates(
    dynalist, file_id: str, task_system: dict, status_buckets: dict,
    client_cls: type = DynalistClient, color_codes: dict = COLOR_CODES,
) -> list:
    """Read-only scan for steps colored for `task_system`'s own "vetted_for_unattended_automation" role (orange, in kanban.json - "auto" is this function's own name for the ROLE, not the color; a different task system could assign a different color to the same role without this name becoming wrong) under this context's "doing"/"waiting" buckets - candidates a `run-auto` CLI command can act on."""
    candidates = []
    for task, step in _scan_current_auto_steps(dynalist, file_id, task_system, status_buckets, client_cls, color_codes):
        base = {
            "task_id": task.id, "task_content": task.content,
            "step_id": step.id, "step_content": step.content,
        }
        note = step.note or ""
        m = _ACTION_TAG_RE.search(note)
        if m:
            candidates.append({
                **base, "kind": "action",
                "action_tool": m.group(1), "action_name": m.group(2),
            })
            continue
        first_line, rest = _note_paragraphs(note)
        if parse_auto_command_line(first_line) is not None:
            # A #tool action -flags vocabulary line - only runnable once
            # translate-auto has rendered a second paragraph; until then
            # it's not a real command (running "#tasks migrate-source workflow"
            # verbatim would be wrong) - excluded, same as an empty note,
            # to be picked up once translated (see
            # find_untranslated_auto_vocab_steps below, the complementary
            # "not yet translated" half).
            if rest:
                candidates.append({**base, "kind": "command", "command": rest})
        elif note.strip():
            candidates.append({**base, "kind": "command", "command": note.strip()})
        # else: empty note - not mechanically actionable, excluded.
    return candidates


def find_untranslated_auto_vocab_steps(
    dynalist, file_id: str, task_system: dict, status_buckets: dict,
    client_cls: type = DynalistClient, color_codes: dict = COLOR_CODES,
) -> list:
    """Read-only: every current auto-colored step whose note's first line
    parses via `parse_auto_command_line()` and has NO second paragraph
    yet - the complementary half of `find_auto_candidates()`, which
    deliberately EXCLUDES these (not yet mechanically runnable).
    `translate_auto_command_notes()` is what actually renders them;
    `cli.py`'s own `translate-auto` verb is this function's real caller -
    it can't reuse `find_auto_candidates`'s own results here, since an
    untranslated vocabulary step is precisely what that function leaves
    out. Returns a plain list of step ids (matching
    `translate_auto_command_notes()`'s own `step_ids` parameter)."""
    step_ids = []
    for _task, step in _scan_current_auto_steps(dynalist, file_id, task_system, status_buckets, client_cls, color_codes):
        note = step.note or ""
        if _ACTION_TAG_RE.search(note):
            continue
        first_line, rest = _note_paragraphs(note)
        if parse_auto_command_line(first_line) is not None and not rest:
            step_ids.append(step.id)
    return step_ids


def parse_auto_command_line(line: str) -> Optional[Tuple[str, str, dict]]:
    line = (line or "").strip()
    if not line:
        return None
    try:
        parts = shlex.split(line)
    except ValueError:
        return None  # unbalanced quotes etc - not a valid grammar line
    if len(parts) < 2:
        return None
    m = _AUTO_VOCAB_TOOL_RE.match(parts[0])
    if not m:
        return None
    tool = m.group(1)
    action_name = parts[1]
    rest = parts[2:]
    if len(rest) % 2 != 0:
        return None
    flags = {}
    for i in range(0, len(rest), 2):
        flag_token, value = rest[i], rest[i + 1]
        if not flag_token.startswith("-"):
            return None
        flags[flag_token.lstrip("-").replace("-", "_")] = value
    return tool, action_name, flags


def translate_auto_command_notes(
    dynalist, file_id: str, step_ids, platform: str, commit: bool = False,
) -> dict:
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    counts = {"translated": 0, "no_template": 0, "already_translated": 0}

    for step_id in step_ids:
        step = by_id.get(step_id)
        if step is None:
            continue
        note = step.note or ""
        first_line, rest = _note_paragraphs(note)
        parsed = parse_auto_command_line(first_line)
        if parsed is None:
            continue
        if rest:
            counts["already_translated"] += 1
            continue

        tool, action_name, flags = parsed
        rendered = command_template_loader.render_command_template(tool, action_name, platform, flags)
        if rendered is None:
            counts["no_template"] += 1
            continue

        verb = "+ translate" if commit else "[dry-run] would translate"
        print(f"  {verb} {step.content!r}: {rendered}")
        if commit:
            dynalist.edit_node(file_id, step.id, note=f"{note}\n\n{rendered}")
        counts["translated"] += 1

    return counts


DEFAULT_SESSION_TAG = "#agent"
_SESSION_TAG_SHAPE_RE = re.compile(r"#\w[\w-]*")


def session_tag_pattern(tag: str = DEFAULT_SESSION_TAG) -> "re.Pattern":
    """Compile the title matcher for a context's session tag (`#agent`
    unless the client's tasks.json sets `session_tag`; `#ai` names the #ai
    tool). The tag must look like a title tag (`#` then a word); it matches
    only as a whole tag, so `#agent` never matches `#agents`."""
    if not isinstance(tag, str) or not _SESSION_TAG_SHAPE_RE.fullmatch(tag):
        raise ValueError(f"session tag must be '#' followed by a word, got {tag!r}")
    return re.compile(re.escape(tag) + r"(?![\w-])")


def find_session_candidates(dynalist, file_id: str, buckets: list, client_cls: type = DynalistClient,
                            session_tag: str = DEFAULT_SESSION_TAG) -> list:
    """Read-only scan for session-tagged tasks/steps (`#agent` by default; a client sets its own with `session_tag` in tasks.json) - items meant for an INTERACTIVE session (not an unattended sweep) to read and respond to, typically by adding subtasks."""
    tag_re = session_tag_pattern(session_tag)
    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]

    candidates = []

    def walk_node(node, bucket_title, task, path, child_index=None):
        if node is None or node.checked:
            return
        node_path = path + [(node.id, node.content, child_index)]
        if tag_re.search(node.content):
            candidates.append({
                "bucket": bucket_title,
                "task_id": task.id,
                "task_content": task.content,
                "matched_on": "step" if node is not task else "task",
                "step_id": None if node is task else node.id,
                "step_content": None if node is task else node.content,
                "path": node_path,
            })
        for child_index, child_id in enumerate(node.children, start=1):
            child = by_id.get(child_id)
            if child is not None:
                walk_node(child, bucket_title, task, node_path, child_index=child_index)

    for bucket_title in buckets:
        bucket = client_cls.find_child_by_content(by_id, root_id, bucket_title)
        if bucket is None:
            continue
        for task_index, task_id in enumerate(bucket.children, start=1):
            task = by_id.get(task_id)
            if task is None or task.checked:
                continue
            walk_node(task, bucket_title, task, [], child_index=task_index)
    return candidates


def seed_next_task_id(dynalist, file_id: str, client_cls: type = DynalistClient) -> int:
    """One-time scan of EVERY node in the document (not just top-level bucket children - a manually-numbered task could be anywhere) for an existing `#N` id, returning one past the highest found (`task_fields.next_task_id()`)."""
    doc = dynalist.read_doc(file_id)
    ids = []
    for node in doc["nodes"]:
        existing_id, _ = task_fields.parse_task_id(node.get("content", "") or "")
        if existing_id is not None:
            ids.append(existing_id)
    return task_fields.next_task_id(ids)


def assign_task_ids(
    dynalist, file_id: str, buckets: list, next_id: Optional[int],
    commit: bool = False, client_cls: type = DynalistClient,
    done_bucket: Optional[str] = None,
) -> Tuple[int, int]:
    """Assigns a `#N ` id (`task_fields.compose_task_id`) to every TOP-LEVEL task (a bucket's direct child) that doesn't already have one - covers a task added directly through the provider's own UI (Dynalist, a markdown editor), which never went through cli.py's `add_task()` (the only other place an id gets assigned)."""
    if next_id is None:
        next_id = seed_next_task_id(dynalist, file_id, client_cls=client_cls)
        print(f"  (seeding task_ids.next_id at {next_id} - first activation for this context)")

    doc = dynalist.read_doc(file_id)
    by_id = dynalist.index_nodes(doc["nodes"])
    root_id = doc["nodes"][0]["id"]

    assigned = 0
    for bucket_title in buckets:
        if done_bucket is not None and bucket_title == done_bucket:
            continue
        bucket = client_cls.find_child_by_content(by_id, root_id, bucket_title)
        if bucket is None:
            continue
        for child_id in bucket.children:
            child = by_id.get(child_id)
            if child is None:
                continue
            existing_id, _ = task_fields.parse_task_id(child.content)
            if existing_id is not None:
                continue
            new_content = task_fields.compose_task_id(child.content, next_id)
            print(f"  + #{next_id}: {child.content!r} -> {new_content!r}")
            if commit:
                dynalist.edit_node(file_id, child.id, content=new_content)
            next_id += 1
            assigned += 1

    return assigned, next_id


def sweep(
    dynalist, file_id: str, task_system: dict, status_buckets: dict,
    done_archive: Optional[dict] = None, commit: bool = False,
    client_cls: type = DynalistClient, color_codes: dict = COLOR_CODES,
    task_ids: Optional[dict] = None, buckets: Optional[list] = None,
    platform: Optional[str] = None,
    on_task_done: Optional[Callable[[str, str], None]] = None,
    checkboxes: Optional[dict] = None,
    done_only_buckets: Optional[list] = None,
) -> dict:
    """Runs all seven operations: task ids, recurring templates, move tasks, Done-filing (between move-tasks and stale-cleanup - a newly completed task should be filed before it's considered for staleness), stale-Done cleanup, purging marked Done items (opt-in), and bucket auto-counts last, so each count reflects the board after the moves (task-id assignment comes first, since it's about establishing a task's own identity, logically prior to anything else here)."""
    housekeeping = task_system.get("housekeeping", {})
    movement = task_system.get("movement", {})

    print("=== task ids ===")
    if task_ids and task_ids.get("enabled"):
        task_ids_assigned, task_ids_next = assign_task_ids(
            dynalist, file_id, buckets or [], task_ids.get("next_id"), commit=commit, client_cls=client_cls,
            done_bucket=status_buckets.get("done"),
        )
    else:
        print("  (disabled for this context)")
        task_ids_assigned, task_ids_next = 0, None

    print("=== recurring templates ===")
    recurring_copied = copy_recurring_dated_tasks(
        dynalist, file_id, status_buckets,
        lead_days=movement.get("recurring_templates", {}).get("default_lead_days", 7),
        commit=commit, client_cls=client_cls, platform=platform,
        recurring_bucket=movement.get("recurring_templates", {}).get("bucket"),
        checkboxes=checkboxes,
    )

    print("=== move tasks ===")
    moved = reconcile(dynalist, file_id, task_system, status_buckets, commit=commit,
                       client_cls=client_cls, color_codes=color_codes, on_task_done=on_task_done,
                       done_only_buckets=done_only_buckets)

    print("=== file unsorted Done items ===")
    if done_archive:
        done_filed = file_unsorted_done_tasks(
            dynalist, file_id, status_buckets, done_archive, commit=commit, client_cls=client_cls,
        )
    else:
        print("  (no done_archive configured for this context)")
        done_filed = 0

    print("=== stale Done cleanup ===")
    if housekeeping.get("stale_done_cleanup", {}).get("enabled"):
        stale_cleared = clear_stale_done_subtasks(
            dynalist, file_id, status_buckets, done_archive=done_archive,
            stale_days=housekeeping.get("stale_done_cleanup", {}).get("stale_after_days", 7),
            commit=commit, client_cls=client_cls,
        )
    else:
        print("  (disabled for this task system)")
        stale_cleared = 0

    print("=== purge marked Done items ===")
    purge_cfg = housekeeping.get("purge_marked_done", {})
    if purge_cfg.get("enabled"):
        done_purged = purge_marked_done(
            dynalist, file_id, status_buckets, done_archive=done_archive,
            marker=purge_cfg.get("marker", "AI: Purge-ready"),
            after_days=purge_cfg.get("after_days", 7),
            commit=commit, client_cls=client_cls,
        )
    else:
        print("  (disabled for this context)")
        done_purged = 0

    # Counted last, so a heading's count reflects the tasks the steps above
    # copied, moved, and filed. A dry run counts the board as it is now.
    print("=== bucket counts ===")
    if housekeeping.get("bucket_auto_counts", {}).get("enabled"):
        bucket_counts_changed = update_bucket_counts(dynalist, file_id, task_system, commit=commit)
    else:
        print("  (disabled for this task system)")
        bucket_counts_changed = 0

    return {
        "task_ids_assigned": task_ids_assigned,
        "task_ids_next": task_ids_next,
        "bucket_counts_changed": bucket_counts_changed,
        "recurring_copied": recurring_copied,
        "moved": moved,
        "done_filed": done_filed,
        "done_purged": done_purged,
        "stale_cleared": stale_cleared,
    }
