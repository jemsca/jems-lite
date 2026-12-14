"""jems-tables' "local" provider — one JSON file per table under a base directory."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

_JEMS_ROOT = Path(__file__).resolve().parents[4]
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))

from shared.data.file_lock import FileLock  # noqa: E402


class LocalJsonProvider:
    CAPABILITIES = frozenset({"list_tables", "read_table", "write_rows", "create_item"})

    def __init__(self, base_dir: str, records_key: str = "rows"):
        self.base_dir = Path(base_dir)
        self.records_key = records_key

    def _path(self, table_name: str) -> Path:
        return self.base_dir / f"{table_name}.json"

    def list_tables(self) -> List[str]:
        if not self.base_dir.is_dir():
            return []
        return sorted(p.stem for p in self.base_dir.glob("*.json"))

    def read_table(self, table_name: str) -> List[Dict[str, Any]]:
        path = self._path(table_name)
        if not path.exists():
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get(self.records_key, [])

    def write_rows(self, table_name: str, rows: List[Dict[str, Any]]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        doc = {
            "_meta": {
                "written_at": datetime.now(timezone.utc).isoformat(),
                "count": len(rows),
            },
            "rows": rows,
        }
        with open(self._path(table_name), "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.write("\n")

    def create_item(self, table_name: str, fields: Dict[str, Any]) -> str:
        """Append one row under a lock, so two writers both land (a stock
        count entered at the same moment as another); returns its `id`,
        given or generated. Rows in the file keep their order."""
        if self.records_key != "rows":
            raise PermissionError("This table is read through records_key and is read-only from jems.")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        row = dict(fields)
        row["id"] = str(row.get("id") or uuid.uuid4().hex)
        with FileLock(self.base_dir / f".{table_name}.lock"):
            rows = self.read_table(table_name)
            if any(isinstance(r, dict) and str(r.get("id")) == row["id"] for r in rows):
                raise ValueError(f"A row with id {row['id']!r} is already in table {table_name!r}.")
            self.write_rows(table_name, rows + [row])
        return row["id"]
