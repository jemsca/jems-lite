"""task_records_provider.py - #tasks' own #tables-backed store for structured
Task records, same dependency-injected shape #groups', #contacts',
#locations', and #iam's own `providers/tables/tables_provider.py` use: it
takes any already-built #tables-compatible object (duck-typed to
`read_table`/`write_rows`) and is never named or shaped around one storage
technology.

One row per task. #hub's `tables.write_rows` bounds every row value to a
scalar, so the list and object fields are JSON-encoded on the row.

An upsert reads the whole table and writes it back, so it holds a lock file
(`lock_path`, from the factory: `data/tasks/.records-<instance>.lock` in the
client folder) from the read to the write: two upserts at the same moment on
one host (the operator app's sync and a supervisor's edit, say) then keep
both changes. Hosts that don't share the client folder aren't serialized.

`item_writes` (the instance's `"writes": "items"`) writes each changed task
as its own row (`update_item`, or `create_item` for a new one) instead of
writing the whole table back, all of an upsert's rows in one
`tables.upsert_items` call when the client routes it (one transaction on a
database instance), else one call a row. Use it on a store with item operations (a
database instance): #hub bounds a whole-table write to 2 MB, which a site's
task table outgrows, while one task's row stays small.

A read can be narrowed at the store (`list_tasks(where=...)`, built by
record_query.py): one `where` list (tables.read_table's typed `where`) for a
store that takes `read_where`. Its rows come back in the table's own order,
the same order a whole read gives, so the caller's selection over them is
the same. `get_task`, `list_tasks_by_id`, and an item-write upsert read only
the rows of the tasks they name. A store that cannot query (a JSON-file instance) rejects
`where` with OPERATION_REJECTED; the provider then reads the whole table,
as before, and does not ask again.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from task_record import Assignment, Task  # noqa: E402

_ENGINE_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..")
if _ENGINE_ROOT not in sys.path:
    sys.path.insert(0, _ENGINE_ROOT)
from shared.data.file_lock import FileLock  # noqa: E402

_LIST_FIELDS = ("assignments", "group_ids", "metrics")
_OBJECT_FIELDS = ("custom_fields", "source")
MAX_IN = 1000  # tables.read_table's bound on an `in` list
MAX_GROUPS = 8  # and on an `any` criterion's groups
BATCH_ITEMS = 500  # tables.upsert_items' bound on rows a call
# The refusals of tables.upsert_items that mean it was not taken at all, so
# nothing was written and the rows may go one at a time instead: a #hub
# without it, a client with no route for it (or for a single write it stands
# for), or a caller its route or #tables does not allow.
BATCH_REFUSED = frozenset({
    "UNKNOWN_CAPABILITY", "CAPABILITY_DISABLED", "CALLER_NOT_ALLOWED", "ROUTE_NOT_CONFIGURED",
    "ROUTE_REQUIRED", "INVALID_ROUTE", "INVALID_CALLER", "TARGET_INSTANCE_NOT_CONFIGURED",
})


# The refusals of a read with `select` that mean the store or #hub does not
# take it, so whole rows are read instead.
STAMP_REFUSED = frozenset({"OPERATION_REJECTED", "INVALID_INPUT"})


def _to_row(task: Task) -> Dict[str, Any]:
    row = task.to_dict()
    for name in _LIST_FIELDS + _OBJECT_FIELDS:
        row[name] = json.dumps(row[name])
    return row


def _from_row(row: Dict[str, Any]) -> Task:
    decoded = {key: value for key, value in row.items() if key in Task.__dataclass_fields__}
    for name, empty in [(n, []) for n in _LIST_FIELDS] + [(n, {}) for n in _OBJECT_FIELDS]:
        value = decoded.get(name)
        if isinstance(value, str):
            value = json.loads(value) if value else empty
        decoded[name] = empty if value is None else value
    return Task.from_dict(decoded)


class StampedTask:
    """A stored record's selected fields, as select_tasks reads them (a
    stamp's read, `stamp_rows`): the fields a read leaves out keep Task's
    defaults, and nothing else is checked, so many rows cost little."""

    window = Task.window
    # Task's defaults, worked out once: a stamp reads thousands of rows.
    _DEFAULTS = {name: spec.default for name, spec in Task.__dataclass_fields__.items()
                 if not callable(spec.default_factory)}
    _FACTORIES = tuple((name, spec.default_factory) for name, spec in Task.__dataclass_fields__.items()
                       if callable(spec.default_factory))

    def __init__(self, row: Dict[str, Any]):
        values = dict(self._DEFAULTS)
        for name, factory in self._FACTORIES:
            values[name] = factory()
        decoded = {key: value for key, value in row.items() if key in values}
        for name, empty in [(n, []) for n in _LIST_FIELDS] + [(n, {}) for n in _OBJECT_FIELDS]:
            if name in decoded:
                value = decoded[name]
                if isinstance(value, str):
                    value = json.loads(value) if value else empty
                decoded[name] = empty if value is None else value
        if "assignments" in decoded:
            decoded["assignments"] = [Assignment.from_dict(a) for a in decoded["assignments"]]
        for name, value in decoded.items():
            values[name] = "" if value is None and isinstance(values[name], str) else value
        self.__dict__.update(values)


class TablesTaskRecordsProvider:
    CAPABILITIES = frozenset({"list_task_records", "get_task_record", "upsert_task_records"})

    def __init__(self, tables_provider: Any, table: str = "tasks", lock_path: Optional[Path] = None,
                 item_writes: bool = False):
        self._store = tables_provider
        self._table = table
        self._lock_path = lock_path
        self._item_writes = item_writes
        self._queries = callable(getattr(tables_provider, "read_where", None))
        self._batches = True

    def _query(self, where: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
        """The rows matching `where`, in table order, or None when the store
        cannot query (it is then not asked again)."""
        if not self._queries:
            return None
        try:
            return self._store.read_where(self._table, where)
        except Exception as error:  # noqa: BLE001 - only a store that cannot query falls back
            if getattr(error, "code", None) != "OPERATION_REJECTED":
                raise
            self._queries = False
            return None

    def list_tasks(self, where: Optional[List[Dict[str, Any]]] = None) -> List[Task]:
        """Every task, or (with `where`) at least the tasks it matches, in
        table order."""
        rows = self._query(where) if where else None
        return [_from_row(row) for row in (self._store.read_table(self._table) if rows is None else rows)]

    def stamp_rows(self, where: Optional[List[Dict[str, Any]]], select: List[str]) -> Optional[tuple]:
        """Only the `select` columns of the rows `where` matches (every row
        without it), as StampedTask records, and which build of the store
        this is (or None): for a stamp of the records a request matches,
        read without their large fields. None when the store cannot select
        or query (a JSON-file instance, or an older #tables or #hub): the
        caller then reads whole rows."""
        read_select = getattr(self._store, "read_select", None)
        if not callable(read_select) or (where and not self._queries):
            return None
        try:
            rows, built = read_select(self._table, select, where)
        except Exception as error:  # noqa: BLE001 - only a store that cannot select falls back
            if getattr(error, "code", None) not in STAMP_REFUSED:
                raise
            return None
        return [StampedTask(row) for row in rows], built

    def _rows_for(self, task_ids: List[str]) -> Optional[List[Dict[str, Any]]]:
        """The stored rows of these tasks, or None when the store cannot
        query or they are too many for one read."""
        ids = sorted({task_id for task_id in task_ids if isinstance(task_id, str) and task_id})
        if not ids:
            return []
        groups = [[{"column": "task_id", "op": "in", "value": ids[i:i + MAX_IN]}] for i in range(0, len(ids), MAX_IN)]
        if len(groups) > MAX_GROUPS:
            return None
        rows = self._query(groups[0] if len(groups) == 1 else [{"any": groups}])
        wanted = set(ids)
        return None if rows is None else [row for row in rows if row.get("task_id") in wanted]

    def list_tasks_by_id(self, task_ids: Iterable[str]) -> List[Task]:
        """The stored tasks among `task_ids`, in table order: read by id
        when the store can query, else picked from the whole table."""
        wanted = {task_id for task_id in task_ids if isinstance(task_id, str) and task_id}
        rows = self._rows_for(list(wanted))
        if rows is None:
            rows = [row for row in self._store.read_table(self._table) if row.get("task_id") in wanted]
        return [_from_row(row) for row in rows]

    def get_task(self, task_id: str) -> Optional[Task]:
        rows = self._rows_for([task_id])
        for row in self._store.read_table(self._table) if rows is None else rows:
            if row.get("task_id") == task_id:
                return _from_row(row)
        return None

    def upsert_tasks(self, tasks: Iterable[Task]) -> None:
        """Insert or replace each task by `task_id`, in one table write. An
        existing task keeps its `created_at`."""
        with FileLock(self._lock_path) if self._lock_path else nullcontext():
            self._upsert(tasks)

    def _upsert(self, tasks: Iterable[Task]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        forget = getattr(self._store, "forget", None)
        if callable(forget):  # a caching store: read the table as it is now, under the lock
            forget(self._table)
        if self._item_writes:
            tasks = list(tasks)
            named = self._rows_for([task.task_id for task in tasks])
            rows = list(self._store.read_table(self._table)) if named is None else named
            self._write_items(tasks, rows, {row.get("task_id"): index for index, row in enumerate(rows)}, now)
            return
        rows = list(self._store.read_table(self._table))
        position = {row.get("task_id"): index for index, row in enumerate(rows)}
        for task in tasks:
            index = position.get(task.task_id)
            task.created_at = (rows[index].get("created_at") or now) if index is not None else now
            task.updated_at = now
            if index is None:
                position[task.task_id] = len(rows)
                rows.append(_to_row(task))
            else:
                rows[index] = _to_row(task)
        self._store.write_rows(self._table, rows)

    def _write_items(self, tasks: Iterable[Task], rows: List[Dict[str, Any]],
                     position: Dict[Any, int], now: str) -> None:
        """One row per task: update the existing row, or create a new one.
        A new row leaves out empty (None) values, which the store fills
        with its own empty value. A store with `upsert_items` (#tables'
        batch write through #hub) takes them all in one call, in one
        transaction where its provider has one; one that refuses the batch
        form (BATCH_REFUSED: nothing was written) takes them one at a time."""
        written: Dict[str, Dict[str, Any]] = {}
        items: List[Dict[str, Any]] = []
        for task in tasks:
            index = position.get(task.task_id)
            existing = rows[index] if index is not None else written.get(task.task_id)
            task.created_at = (existing.get("created_at") or now) if existing is not None else now
            task.updated_at = now
            row = _to_row(task)
            if existing is not None:
                items.append({"item_id": task.task_id,
                              "fields": {key: value for key, value in row.items() if key != "task_id"}})
            else:
                items.append({"fields": {key: value for key, value in row.items() if value is not None}})
            written[task.task_id] = row
        if self._batch_writes(items):
            return
        for item in items:
            if "item_id" in item:
                self._store.update_item(self._table, item["item_id"], item["fields"])
            else:
                self._store.create_item(self._table, item["fields"])

    def _batch_writes(self, items: List[Dict[str, Any]]) -> bool:
        """Write `items` in batches of BATCH_ITEMS; False when the store
        cannot (it is then not asked again) and nothing was written."""
        upsert = getattr(self._store, "upsert_items", None)
        if not items or not self._batches or not callable(upsert):
            return False
        for start in range(0, len(items), BATCH_ITEMS):
            try:
                upsert(self._table, items[start:start + BATCH_ITEMS])
            except Exception as error:  # noqa: BLE001 - only a refusal of the batch form falls back
                if start or getattr(error, "code", None) not in BATCH_REFUSED:
                    raise
                self._batches = False
                return False
        return True
