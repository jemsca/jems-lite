"""JSON-stdio handler for hub-routed structured table capabilities."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import sys
import inspect
from pathlib import Path
from typing import Optional

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
sys.path.insert(0, str(_JEMS_ROOT))

from shared.broker import tool_health  # noqa: E402
from shared.config import connector_loader  # noqa: E402
from tables_factory import build_tables_provider  # noqa: E402

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
CLIENTS_ROOT = Path(os.environ.get("JEMS_CLIENTS_ROOT", "C:/clients"))
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_CAPABILITIES = {
    "tables.list_tables",
    "tables.read_table",
    "tables.read_tables",
    "tables.write_rows",
    "tables.columns",
    "tables.titles",
    "tables.create_item",
    "tables.update_item",
    "tables.upsert_items",
    "tables.delete_item",
    "tables.attach_item_file",
    "tables.permissions",
}
_READ_CALLERS = {"audit", "register", "contacts", "groups", "locations", "accounts", "tree", "schedule", "bookkeeping", "webapp", "shift", "iam", "tasks", "filter", "reports", "widgets", "faq", "views", "search", "settings"}  # faq: read-only, its entries as rows; search: read-only, rows it ranks; views: #widgets' old caller id, until the aliases go
_REGISTER_ONLY_CAPABILITIES = {"tables.columns", "tables.permissions"}
# filter: its saved queries, one row at a time (saved_queries writes "items"),
# so two people saving at once never overwrite each other's row.
# tasks: one task record's row at a time, on an instance whose task table is
# too big for a whole-table write (the task-records instance's "writes": "items").
_WRITE_CALLERS = {"register", "accounts", "bookkeeping", "webapp", "filter", "tasks"}
_ATTACH_CALLERS = {"bookkeeping"}
# #audit only appends rows (its log is append-only), so it may create items
# but never update, delete, or replace them.
_APPEND_CALLERS = {"audit"}
_REPLACE_CALLERS = {"register", "contacts", "tree", "schedule", "bookkeeping", "webapp", "iam", "groups", "locations", "shift", "tasks", "filter", "settings"}
# tables.upsert_items: at most this many rows a call.
MAX_BATCH_ITEMS = 500
_WHERE_OPS = {"eq", "in", "gte", "lte", "between", "contains"}
_ENVELOPE_KEYS = {
    "protocol", "request_id", "client", "caller", "capability", "input",
}
_OPTIONAL_ENVELOPE_KEYS = {"idempotency_key", "route"}


def _response(
    request_id: Optional[str],
    status: str,
    result: object = None,
    error: Optional[dict] = None,
) -> dict:
    response = {
        "protocol": "jems.response.v1",
        "request_id": request_id,
        "status": status,
    }
    if status == "succeeded":
        response["result"] = result
    else:
        response["error"] = error
    return response


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code,
        "message": message,
        "retryable": False,
    })


def _fields(data: object, required: set[str], optional: set[str] = frozenset()) -> bool:
    return (
        isinstance(data, dict)
        and required.issubset(data)
        and not (set(data) - required - optional)
    )


def _finite_json(value: object) -> bool:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def _require_provider_method(provider, method: str) -> None:
    """Reject unsupported operations as input/capability errors, not crashes."""
    capabilities = getattr(provider, "CAPABILITIES", None)
    aliases = {"read_table": "read"}
    if isinstance(capabilities, (set, frozenset, list, tuple)):
        if method not in capabilities and aliases.get(method) not in capabilities:
            raise NotImplementedError(f"The configured tables provider does not support {method}.")
    if not callable(getattr(provider, method, None)):
        raise NotImplementedError(f"The configured tables provider does not support {method}.")


def _declared_provider_method(provider, method: str):
    """Find a real class method, ignoring dynamic mock attributes."""
    implementation = getattr(type(provider), method, None)
    return getattr(provider, method, None) if callable(implementation) else None


def _accepts_keyword(method, keyword: str) -> bool:
    try:
        parameters = inspect.signature(method).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == keyword or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _build_provider(client: str, instance_name: str):
    return build_tables_provider(client, instance_name, clients_root=CLIENTS_ROOT)


def _run(capability: str, data: dict, provider):
    if capability == "tables.list_tables":
        if not _fields(data, set()):
            raise ValueError("Table listing accepts no arguments.")
        _require_provider_method(provider, "list_tables")
        tables = provider.list_tables()
        if not isinstance(tables, list) or any(not isinstance(name, str) for name in tables):
            raise ValueError("The table provider returned invalid table names.")
        return {"tables": tables}

    if capability == "tables.write_rows":
        if not _fields(data, {"table", "rows"}):
            raise ValueError("Table replacement requires a table name and rows only.")
        table = data["table"]
        if not isinstance(table, str) or not _IDENTIFIER_RE.fullmatch(table) or len(table) > 128:
            raise ValueError("A valid logical table name is required.")
        rows = data["rows"]
        if not isinstance(rows, list) or len(rows) > 10000:
            raise ValueError("Replacement rows must be a list of at most 10000 row objects.")
        if any(not _valid_item_fields(row, allow_null=True) for row in rows):
            raise ValueError("Each replacement row must be a non-empty object of finite JSON scalar values.")
        try:
            payload_size = len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        except (TypeError, ValueError) as error:
            raise ValueError("Replacement rows must contain finite JSON values.") from error
        if payload_size > 2_000_000:
            raise ValueError("Replacement rows exceed the 2 MB request limit.")
        _require_provider_method(provider, "write_rows")
        provider.write_rows(table, rows)
        return {"written": len(rows)}

    if capability == "tables.read_tables":
        if not _fields(data, {"tables"}):
            raise ValueError("Batched table reads require a list of table names only.")
        requested_tables = data["tables"]
        if (
            not isinstance(requested_tables, list) or not requested_tables or len(requested_tables) > 20
            or any(
                not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name) or len(name) > 128
                for name in requested_tables
            )
        ):
            raise ValueError("tables must be a list of 1 to 20 valid logical table names.")
        _require_provider_method(provider, "read_table")
        tables_result = {}
        for name in requested_tables:
            rows = provider.read_table(name)
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("The table provider returned invalid rows.")
            tables_result[name] = rows
        return {"tables": tables_result}

    if capability == "tables.permissions":
        if data:
            raise ValueError("Permission checks take no input.")
        _require_provider_method(provider, "permissions")
        permissions = provider.permissions()
        if not isinstance(permissions, dict) or not isinstance(permissions.get("roles"), list):
            raise ValueError("The table provider returned invalid permissions.")
        return permissions

    table = data.get("table")
    if not isinstance(table, str) or not _IDENTIFIER_RE.fullmatch(table) or len(table) > 128:
        raise ValueError("A valid logical table name is required.")

    if capability == "tables.read_table":
        if not _fields(data, {"table"}, {"limit", "offset", "where", "after", "select"}):
            raise ValueError("Table reads require a table name and optional row limit, offset, where, after, and select.")
        limit = data.get("limit")
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10000
        ):
            raise ValueError("Row limit must be between 1 and 10000.")
        offset = data.get("offset", 0)
        if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 1000000:
            raise ValueError("Row offset must be between 0 and 1000000.")
        _require_provider_method(provider, "read_table")
        where = data.get("where")
        if "select" in data:
            return _read_select(provider, table, data["select"], where, limit, offset, "after" in data)
        if "after" in data:
            return _read_after(provider, table, data["after"], where, limit, offset)
        if where is not None:
            return _read_where(provider, table, where, limit, offset)
        next_offset = None
        read_page = _declared_provider_method(provider, "read_page")
        if limit is not None and read_page is not None:
            rows, has_more = read_page(table, limit=limit, offset=offset)
            next_offset = offset + limit if has_more else None
        elif limit is not None and _accepts_keyword(provider.read_table, "limit"):
            read_limit = limit if offset == 0 else offset + limit + 1
            all_rows = provider.read_table(table, limit=read_limit)
            rows = all_rows if offset == 0 else all_rows[offset:offset + limit]
            if offset and len(all_rows) > offset + limit:
                next_offset = offset + len(rows)
        else:
            if limit is None:
                all_rows = provider.read_table(table)
                rows = all_rows[offset:]
            else:
                all_rows = provider.read_table(table)
                rows = all_rows[offset:offset + limit]
                if len(all_rows) > offset + limit:
                    next_offset = offset + len(rows)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("The table provider returned invalid rows.")
        return {"rows": rows, "next_offset": next_offset}
    if capability == "tables.columns":
        if not _fields(data, {"table"}):
            raise ValueError("Column metadata accepts a table name only.")
        _require_provider_method(provider, "columns")
        columns = provider.columns(table)
        if not isinstance(columns, dict) or any(
            not isinstance(display_name, str)
            or not isinstance(metadata, dict)
            or set(metadata) != {"name", "kind", "ro"}
            or not isinstance(metadata["name"], str)
            or not metadata["name"]
            or not isinstance(metadata["kind"], str)
            or not isinstance(metadata["ro"], bool)
            for display_name, metadata in columns.items()
        ):
            raise ValueError("The table provider returned invalid column metadata.")
        return {"columns": columns}
    if capability == "tables.titles":
        if not _fields(data, {"table"}):
            raise ValueError("Title lookups accept a table name only.")
        _require_provider_method(provider, "titles")
        titles = provider.titles(table)
        if not isinstance(titles, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in titles.items()
        ):
            raise ValueError("The table provider returned invalid titles.")
        return {"titles": titles}
    if capability == "tables.create_item":
        if not _fields(data, {"table", "fields"}):
            raise ValueError("Item creation requires a table and fields only.")
        fields = data["fields"]
        if not _valid_item_fields(fields):
            raise ValueError("Item fields must be a non-empty object of finite JSON scalar values.")
        _require_provider_method(provider, "create_item")
        item_id = provider.create_item(table, fields)
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("The table provider returned an invalid item id.")
        return {"item_id": item_id}
    if capability == "tables.update_item":
        if not _fields(data, {"table", "item_id", "fields"}):
            raise ValueError("Item updates require a table, item id, and fields only.")
        item_id, fields = data["item_id"], data["fields"]
        if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 128:
            raise ValueError("A valid item id is required.")
        if not _valid_item_fields(fields, allow_null=True, allow_string_arrays=True):
            raise ValueError("Item fields must be finite JSON scalar values or arrays of strings.")
        _require_provider_method(provider, "update_item")
        provider.update_item(table, item_id, fields)
        return {"updated": True}
    if capability == "tables.upsert_items":
        return _upsert_items(table, data, provider)
    if capability == "tables.attach_item_file":
        if not _fields(data, {"table", "item_id", "filename", "content_base64"}):
            raise ValueError("Item attachment requires a table, item id, filename, and base64 content.")
        item_id = data["item_id"]
        filename = data["filename"]
        content_base64 = data["content_base64"]
        if (
            not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 128
            or not isinstance(filename, str) or not filename.strip() or len(filename) > 255
            or not isinstance(content_base64, str) or len(content_base64) > 20_000_000
        ):
            raise ValueError("Invalid item attachment input.")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("Attachment content must be valid base64.") from error
        _require_provider_method(provider, "attach_item_file")
        provider.attach_item_file(table, item_id, filename, content)
        return {"attached": True}
    if capability == "tables.delete_item":
        if not _fields(data, {"table", "item_id"}):
            raise ValueError("Item deletion requires a table and item id only.")
        item_id = data["item_id"]
        if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 128:
            raise ValueError("A valid item id is required.")
        _require_provider_method(provider, "delete_item")
        provider.delete_item(table, item_id)
        return {"deleted": True}
    raise ValueError("The requested capability is not supported.")


def _batch_items(data: dict) -> list:
    """The rows of a `tables.upsert_items` call, each checked exactly as its
    single write is: `{"fields"}` as tables.create_item's, `{"item_id",
    "fields"}` as tables.update_item's. Every row is checked before any is
    written."""
    if not _fields(data, {"table", "items"}):
        raise ValueError("A batch item write requires a table and items only.")
    items = data["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_ITEMS:
        raise ValueError(f"items must be a list of 1 to {MAX_BATCH_ITEMS} rows.")
    checked = []
    for number, item in enumerate(items, 1):
        if isinstance(item, dict) and "item_id" in item:
            if not _fields(item, {"item_id", "fields"}):
                raise ValueError(f"Row {number}: an update requires an item id and fields only.")
            item_id = item["item_id"]
            if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 128:
                raise ValueError(f"Row {number}: a valid item id is required.")
            if not _valid_item_fields(item["fields"], allow_null=True, allow_string_arrays=True):
                raise ValueError(f"Row {number}: item fields must be finite JSON scalar values or arrays of strings.")
            checked.append({"item_id": item_id, "fields": item["fields"]})
        else:
            if not _fields(item, {"fields"}):
                raise ValueError(f"Row {number}: a new row requires fields only.")
            if not _valid_item_fields(item["fields"]):
                raise ValueError(f"Row {number}: item fields must be a non-empty object of finite JSON scalar values.")
            checked.append({"fields": item["fields"]})
    return checked


def _upsert_items(table: str, data: dict, provider) -> dict:
    """`tables.upsert_items`: create or update several rows in one call. A
    provider with `write_items` (the database provider) writes them in one
    transaction, so a failure leaves every row as it was; any other provider
    writes them one at a time with its own create_item and update_item, as
    single calls would, and a failure part way leaves the rows before it
    written. The reply lists each row's result in order, as its single
    write answers (`{"item_id"}` or `{"updated": true}`), and whether the
    rows were written together (`atomic`)."""
    items = _batch_items(data)
    write_items = _declared_provider_method(provider, "write_items")
    if write_items is not None and "write_items" in getattr(provider, "CAPABILITIES", ()):
        results = write_items(table, items)
        if (not isinstance(results, list) or len(results) != len(items)
                or any(not isinstance(r, dict) for r in results)):
            raise ValueError("The table provider returned invalid batch results.")
        for item, result in zip(items, results):
            if "item_id" not in item and (not isinstance(result.get("item_id"), str) or not result["item_id"]):
                raise ValueError("The table provider returned an invalid item id.")
        return {"items": [{"item_id": r["item_id"]} if "item_id" not in item else {"updated": True}
                          for item, r in zip(items, results)], "atomic": True}
    if any("item_id" not in item for item in items):
        _require_provider_method(provider, "create_item")
    if any("item_id" in item for item in items):
        _require_provider_method(provider, "update_item")
    results = []
    for number, item in enumerate(items, 1):
        try:
            if "item_id" in item:
                provider.update_item(table, item["item_id"], item["fields"])
                results.append({"updated": True})
            else:
                item_id = provider.create_item(table, item["fields"])
                if not isinstance(item_id, str) or not item_id:
                    raise ValueError("The table provider returned an invalid item id.")
                results.append({"item_id": item_id})
        except Exception as error:
            if not results:
                raise
            # Rows before this one are written: say so, so the caller never
            # writes them again as if nothing happened.
            raise PartialBatchError(number, len(results), error) from error
    return {"items": results, "atomic": False}


class PartialBatchError(Exception):
    """A non-transactional batch failed after writing some of its rows."""

    def __init__(self, number: int, written: int, error: Exception):
        self.written = written
        super().__init__(f"Row {number} failed after {written} row(s) were written: {type(error).__name__}: {error}")


def _plain_criterion(item: object) -> bool:
    return (isinstance(item, dict) and set(item) == {"column", "op", "value"}
            and isinstance(item["column"], str) and bool(item["column"]) and len(item["column"]) <= 128
            and item["op"] in _WHERE_OPS)


def _any_criterion(item: object) -> bool:
    """`{"any": [[criteria], ...]}`: 2 to 8 groups of plain criteria, OR of ANDs."""
    groups = item.get("any") if isinstance(item, dict) and set(item) == {"any"} else None
    return (isinstance(groups, list) and 2 <= len(groups) <= 8
            and all(isinstance(group, list) and group and all(_plain_criterion(c) for c in group)
                    for group in groups))


def _check_where(provider, where: object) -> None:
    """Check typed `where` criteria and that the provider can query them."""
    capabilities = getattr(provider, "CAPABILITIES", ())
    if "where" not in capabilities:
        raise NotImplementedError("The configured tables provider does not support where.")
    if not isinstance(where, list) or len(where) > 40 or any(
        not (_plain_criterion(item) or _any_criterion(item)) for item in where
    ) or sum(sum(len(g) for g in item["any"]) if "any" in item else 1 for item in where) > 40:
        raise ValueError(
            f"where must be a list of at most 40 {{column, op, value}} criteria (an any criterion's groups "
            f"included); op is one of {sorted(_WHERE_OPS)}.")
    if any("any" in item for item in where) and "where_any" not in capabilities:
        raise NotImplementedError("The configured tables provider does not support where any.")
    if not _finite_json(where):
        raise ValueError("where values must be finite JSON values.")


def _read_where(provider, table: str, where: object, limit: Optional[int], offset: int) -> dict:
    """A read narrowed by typed criteria, for a provider that can query
    (the database provider). Only column names, operators, and values
    travel; the provider validates columns against the table's schema and
    binds every value as a parameter. An `any` criterion (OR of groups)
    needs a provider that lists `where_any`."""
    _check_where(provider, where)
    if limit is None:
        rows = provider.read_table(table, where=where)
        page, next_offset = rows[offset:], None
    else:
        page, has_more = provider.read_page(table, limit=limit, offset=offset, where=where)
        next_offset = offset + limit if has_more else None
    if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
        raise ValueError("The table provider returned invalid rows.")
    return {"rows": page, "next_offset": next_offset}


_MAX_SELECT = 40


def _read_select(provider, table: str, select: object, where: object, limit: Optional[int], offset: int,
                 after: bool) -> dict:
    """A read of only some columns (`select`), for a caller that needs a
    few small columns of many rows (#tasks' stamp of the records a window
    holds), optionally narrowed by `where`. Only a provider that lists
    `select` (the database provider) takes it; the others refuse it, and
    the caller reads whole rows. Not with `after` or a page: the whole
    match, as one list. The reply adds `built`, which build of the
    database this is (a SQLite file built from seed files), or null."""
    if "select" not in getattr(provider, "CAPABILITIES", ()):
        raise NotImplementedError("The configured tables provider does not support select.")
    if after or limit is not None or offset:
        raise ValueError("A read with select takes no after, limit, or offset.")
    if (not isinstance(select, list) or not 1 <= len(select) <= _MAX_SELECT
            or any(not isinstance(c, str) or not c or len(c) > 128 for c in select) or len(set(select)) != len(select)):
        raise ValueError(f"select must list 1 to {_MAX_SELECT} distinct column names.")
    if where is not None:
        _check_where(provider, where)
    rows = provider.read_table(table, where=where, select=list(select))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("The table provider returned invalid rows.")
    record = getattr(provider, "build_record", None)
    return {"rows": rows, "next_offset": None, "built": record() if callable(record) else None}


_MAX_AFTER_VALUES = 16


def _read_after(provider, table: str, after: object, where: object, limit: Optional[int], offset: int) -> dict:
    """A keyset page, opted into per read with `after`: [] for the first
    page, then the `next_after` the previous page returned (the last row's
    order_by values, then its key). Only a provider that lists `after` (the
    database provider) takes it; the others page by offset, and refuse it
    rather than ignore it, so a caller never mistakes an offset page for a
    stable one. The reply keeps `next_offset` (always None) beside
    `next_after` (None on the last page)."""
    if "after" not in getattr(provider, "CAPABILITIES", ()):
        raise NotImplementedError(
            "The configured tables provider pages by offset only; read it with limit and offset, not after.")
    if limit is None:
        raise ValueError("A read with after needs a row limit.")
    if offset:
        raise ValueError("Read with after or with offset, not both.")
    if (not isinstance(after, list) or len(after) > _MAX_AFTER_VALUES or any(
            value is not None and not isinstance(value, (str, int, float, bool))
            or isinstance(value, str) and len(value) > 2000 for value in after)
            or not _finite_json(after)):
        raise ValueError(
            f"after must be a list of at most {_MAX_AFTER_VALUES} strings, finite numbers, booleans, or nulls.")
    if where is not None:
        _check_where(provider, where)
    page, has_more = provider.read_page(table, limit=limit, where=where, after=after)
    if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
        raise ValueError("The table provider returned invalid rows.")
    next_after = None
    if has_more and page:
        columns = provider.cursor_columns(table)
        next_after = [page[-1].get(column) for column in columns]
    return {"rows": page, "next_offset": None, "next_after": next_after}


def _valid_item_fields(
    value: object, *, allow_null: bool = False, allow_string_arrays: bool = False,
) -> bool:
    if not isinstance(value, dict) or not value or len(value) > 100:
        return False
    for name, item in value.items():
        if (
            not isinstance(name, str) or not name.strip() or len(name) > 128
            or isinstance(item, dict)
            or isinstance(item, list) and (
                not allow_string_arrays
                or len(item) > 100
                or any(not isinstance(entry, str) or len(entry) > 200000 for entry in item)
            )
            or item is None and not allow_null
            or isinstance(item, float) and not math.isfinite(item)
        ):
            return False
        if item is not None and not isinstance(item, (str, int, float, bool, list)):
            return False
        if isinstance(item, str) and len(item) > 200000:
            return False
    return True


def _creates_only(data: object) -> bool:
    """A batch that only creates rows (what an append-only caller may do)."""
    items = data.get("items") if isinstance(data, dict) else None
    return isinstance(items, list) and all(isinstance(i, dict) and "item_id" not in i for i in items)


def handle_request(request: object, target_instance: Optional[str] = None) -> dict:
    """Validate one forwarded request and invoke its configured table operation."""
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        request_id = None
    if (
        not isinstance(request, dict)
        or set(request) - _ENVELOPE_KEYS - _OPTIONAL_ENVELOPE_KEYS
        or not _ENVELOPE_KEYS.issubset(request)
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "Request envelope has missing or unsupported fields.")
    if request["protocol"] != "jems.request.v1":
        return _reject(request_id, "UNSUPPORTED_PROTOCOL", "Request protocol is not supported.")
    if not isinstance(request_id, str):
        return _reject(None, "INVALID_ENVELOPE", "Request request_id must be a non-empty string.")
    if "idempotency_key" in request and (
        not isinstance(request["idempotency_key"], str)
        or not request["idempotency_key"]
        or len(request["idempotency_key"]) > 256
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "idempotency_key must be a non-empty string.")
    if "route" in request and (
        not isinstance(request["route"], str)
        or not _IDENTIFIER_RE.fullmatch(request["route"])
    ):
        return _reject(request_id, "INVALID_ENVELOPE", "route must be a valid logical route alias.")
    if not isinstance(request["client"], str) or not _IDENTIFIER_RE.fullmatch(request["client"]):
        return _reject(request_id, "INVALID_CLIENT", "A valid client identifier is required.")
    if request.get("capability") == "tables.health":  # the status panel's cheap check (shared/broker/tool_health.py)
        return tool_health.respond(request_id, request, "tables", target_instance or os.environ.get(TARGET_INSTANCE_ENV), _response, _reject)
    if not isinstance(request["capability"], str) or request["capability"] not in _CAPABILITIES:
        return _reject(request_id, "UNKNOWN_CAPABILITY", "This handler does not expose the requested capability.")
    caller = request["caller"]
    capability = request["capability"]
    if not isinstance(caller, str) or not _IDENTIFIER_RE.fullmatch(caller):
        return _reject(request_id, "INVALID_CALLER", "A valid caller identifier is required.")
    if caller not in _READ_CALLERS or (
        capability in _REGISTER_ONLY_CAPABILITIES and caller != "register"
        or capability in {"tables.update_item", "tables.delete_item"}
        and caller not in _WRITE_CALLERS
        or capability == "tables.upsert_items" and caller not in _WRITE_CALLERS and not (
            caller in _APPEND_CALLERS and _creates_only(request["input"]))
        or capability == "tables.create_item" and caller not in _WRITE_CALLERS | _APPEND_CALLERS
        or capability == "tables.attach_item_file" and caller not in _ATTACH_CALLERS
        or capability == "tables.write_rows" and caller not in _REPLACE_CALLERS
    ):
        return _reject(
            request_id, "INVALID_CALLER",
            f"#{caller} is not allowed to call {capability}.",
        )
    if not isinstance(request["input"], dict):
        return _reject(request_id, "INVALID_INPUT", "Request input must be an object.")
    instance = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")

    try:
        provider = _build_provider(request["client"], instance)
        result = _run(request["capability"], request["input"], provider)
        if not _finite_json(result):
            raise ValueError("The table operation returned data that is not valid JSON.")
    except PartialBatchError as error:
        print(f"tables request failed: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "PARTIAL_WRITE",
            "message": f"The batch write stopped part way: {error}",
            "retryable": False,
        })
    except (LookupError, PermissionError, ValueError, NotImplementedError) as error:
        return _reject(request_id, "OPERATION_REJECTED", str(error))
    except Exception as error:
        print(f"tables request failed: {type(error).__name__}: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "OPERATION_FAILED",
            "message": f"The table operation failed: {type(error).__name__}: {error}",
            "retryable": False,
        })
    return _response(request_id, "succeeded", result=result)


def main() -> int:
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError:
        response = _reject(None, "INVALID_JSON", "Request is not valid JSON.")
    else:
        response = handle_request(request)
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
