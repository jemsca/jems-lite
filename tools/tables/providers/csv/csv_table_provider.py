"""csv_table_provider.py - jems-tables' own CSV format provider, sitting
on #files (same FORMAT-vs-LOCATION split as `providers/json/
json_table_provider.py`'s own `JsonTableProvider` - see that module's
own docstring for the fuller reasoning).

Real limitation, unavoidable in CSV itself, not a shortcut taken here:
every SCALAR value round-trips as a STRING - CSV has no native type
system, so a written int/bool/None comes back from `read_table()` as
`"123"`/`"True"`/`""` respectively, not the original Python type. A
non-scalar value (a `list`/`dict` - e.g. `Contact.emails`,
`custom_fields`) is written as a JSON string in that cell, and read back
as that same JSON-STRING, not automatically restored to a `list`/`dict`
- a caller that needs it back as structured data calls `json.loads()`
itself. A caller that needs faithful types back end to end should use
`JsonTableProvider` or a real typed backend (SharePoint's own columns
are typed) instead - CSV is for the case where a human wants to open
the export directly in Excel/Sheets as a flat grid, not a faithful data
round-trip.

Column set: the UNION of every row's own keys, in first-occurrence
order - not just the first row's keys, since two rows from the same
migration can legitimately have different optional fields set (e.g. one
Contact has `custom_fields`, another doesn't).
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, List


def _cell(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    if value is None:
        return ""
    return value


class CsvTableProvider:
    """`files_provider` is any already-built #files-compatible object,
    same duck-typed `read_file`/`write_file` contract `JsonTableProvider`
    uses. One CSV file per table, named `"<table_name>.csv"`."""

    CAPABILITIES = frozenset({"read_table", "write_rows"})

    def __init__(self, files_provider: Any, base_folder: str = ""):
        self._files = files_provider
        self._base_folder = base_folder.rstrip("/")

    def _path(self, table_name: str) -> str:
        return f"{self._base_folder}/{table_name}.csv" if self._base_folder else f"{table_name}.csv"

    def read_table(self, table_name: str) -> List[Dict[str, Any]]:
        try:
            raw = self._files.read_file(self._path(table_name))
        except FileNotFoundError:
            return []
        return list(csv.DictReader(io.StringIO(raw)))

    def write_rows(self, table_name: str, rows: List[Dict[str, Any]]) -> None:
        fieldnames: List[str] = []
        seen = set()
        for row in rows:
            for key in row:
                if key not in seen:
                    seen.add(key)
                    fieldnames.append(key)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _cell(v) for k, v in row.items()})
        self._files.write_file(self._path(table_name), buf.getvalue())
