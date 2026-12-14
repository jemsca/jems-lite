
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List


class JsonTableProvider:

    CAPABILITIES = frozenset({"list_tables", "read_table", "write_rows"})

    def __init__(self, files_provider: Any, base_folder: str = "", records_key: str = "rows"):
        self._files = files_provider
        self._base_folder = base_folder.rstrip("/")
        self.records_key = records_key

    def _path(self, table_name: str) -> str:
        return f"{self._base_folder}/{table_name}.json" if self._base_folder else f"{table_name}.json"

    def list_tables(self) -> List[str]:
        prefix = f"{self._base_folder}/" if self._base_folder else ""
        names = []
        for path in self._files.list_files(self._base_folder):
            if path.startswith(prefix) and path.endswith(".json"):
                stem = path[len(prefix):-len(".json")]
                if "/" not in stem:
                    names.append(stem)
        return sorted(names)

    def read_table(self, table_name: str) -> List[Dict[str, Any]]:
        try:
            raw = self._files.read_file(self._path(table_name))
        except FileNotFoundError:
            return []
        return json.loads(raw).get(self.records_key, [])

    def write_rows(self, table_name: str, rows: List[Dict[str, Any]]) -> None:
        doc = {
            "_meta": {"written_at": datetime.now(timezone.utc).isoformat(), "count": len(rows)},
            "rows": rows,
        }
        self._files.write_file(self._path(table_name), json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
