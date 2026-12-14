"""Expose only the configured logical names for a wrapped tables provider."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

_TABLE_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


class ConfiguredTableProvider:
    """Map safe logical table identifiers to provider-native names.

    This prevents caller input from becoming a file path or worksheet name
    and keeps discovery scoped to the client-owned instance configuration.
    """

    def __init__(
        self, provider: Any, tables: Dict[str, str], writable_tables: Optional[List[str]] = None,
    ):
        if not isinstance(tables, dict) or not tables:
            raise ValueError("File-backed tables instances require a non-empty tables mapping.")
        for logical, native in tables.items():
            if (not isinstance(logical, str) or not _TABLE_NAME.fullmatch(logical)
                    or not isinstance(native, str) or not native.strip()):
                raise ValueError("tables must map lowercase logical identifiers to native names.")
        self._provider = provider
        self._tables = dict(tables)
        writable = writable_tables or []
        if (not isinstance(writable, list) or any(name not in self._tables for name in writable)
                or len(set(writable)) != len(writable)):
            raise ValueError("writable_tables must be a unique list of configured logical table names.")
        self._writable_tables = set(writable)
        capabilities = set(getattr(provider, "CAPABILITIES", ())) | {"list_tables"}
        if not self._writable_tables:
            capabilities.discard("write_rows")
        self.CAPABILITIES = frozenset(capabilities)

    def _native(self, table: str) -> str:
        try:
            return self._tables[table]
        except KeyError as error:
            raise LookupError(
                f"No table {table!r} is configured; configured tables: {sorted(self._tables)}"
            ) from error

    def list_tables(self) -> List[str]:
        return sorted(self._tables)

    def read_table(self, table: str):
        return self._provider.read_table(self._native(table))

    def read_page(self, table: str, *, limit: int, offset: int = 0) -> Tuple[list, bool]:
        rows = self.read_table(table)
        page = rows[offset:offset + limit]
        return page, len(rows) > offset + limit

    def columns(self, table: str):
        return self._provider.columns(self._native(table))

    def titles(self, table: str):
        return self._provider.titles(self._native(table))

    def write_rows(self, table: str, rows):
        if table not in self._writable_tables:
            raise PermissionError(f"Table {table!r} is not enabled for full-table replacement writes.")
        return self._provider.write_rows(self._native(table), rows)

    def create_item(self, table: str, fields):
        return self._provider.create_item(self._native(table), fields)

    def update_item(self, table: str, item_id: str, fields):
        return self._provider.update_item(self._native(table), item_id, fields)

    def delete_item(self, table: str, item_id: str):
        return self._provider.delete_item(self._native(table), item_id)
