"""Offline tests for build_tables_provider's connector dispatch, focused on the "local" connector - direct JSON files under a client-relative data folder, no #files hop."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
sys.path.insert(0, str(_JEMS_ROOT))

from tables_factory import build_tables_provider


class TestBuildTablesProviderLocal(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.clients_root = Path(self._tmpdir.name)
        client_dir = self.clients_root / "example"
        client_dir.mkdir()
        (client_dir / "jems.json").write_text(json.dumps({
            "tools": {
                "tables": {
                    "instances": {
                        "example_tables": {
                            "connector": "local",
                            "base_dir": "data",
                            "tables": {"departments": "departments"},
                            "writable_tables": ["departments"],
                        }
                    }
                }
            }
        }), encoding="utf-8")

    def test_relative_base_dir_resolves_under_the_client_directory(self):
        provider = build_tables_provider("example", "example_tables", clients_root=self.clients_root)
        provider.write_rows("departments", [{"name": "production"}])
        written = self.clients_root / "example" / "data" / "departments.json"
        self.assertTrue(written.exists())
        self.assertEqual(provider.read_table("departments"), [{"name": "production"}])

    def test_only_configured_logical_tables_are_exposed(self):
        provider = build_tables_provider("example", "example_tables", clients_root=self.clients_root)
        with self.assertRaises(LookupError):
            provider.read_table("not_configured")


if __name__ == "__main__":
    unittest.main()
