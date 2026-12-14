"""Offline tests for files_factory.py's provider dispatch."""

import json
import tempfile
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import files_factory


def _write_jems_json(root: str, client: str, instances: dict, auth_profiles: dict = None) -> None:
    client_dir = Path(root) / client
    client_dir.mkdir(parents=True, exist_ok=True)
    config = {"tools": {"files": {"instances": instances}}}
    if auth_profiles is not None:
        config["auth_profiles"] = auth_profiles
    (client_dir / "jems.json").write_text(json.dumps(config), encoding="utf-8")


class TestBuildFilesProvider(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_dispatches_to_google_drive(self):
        _write_jems_json(self.tmp.name, "jems", {
            "personal": {"connector": "google-drive", "account": "a@example.com"},
        })
        with patch.object(
            files_factory, "google_drive_client",
            create=True,
        ) as module:
            module.build_client_for_instance.return_value = "drive-client"
            with patch.dict("sys.modules", {"google_drive_client": module}):
                result = files_factory.build_files_provider(
                    "jems", "personal", clients_root=Path(self.tmp.name),
                )
        self.assertEqual(result, "drive-client")

    def test_passes_auth_profiles_through_to_connector_loader(self):
        auth_profiles = {"microsoft_graph": {"tenant_id": "t", "client_id": "c", "client_secret_env": "S"}}
        _write_jems_json(self.tmp.name, "example", {
            "registration": {"connector": "onedrive", "auth_profile": "microsoft_graph", "site_id": "site-1"},
        }, auth_profiles=auth_profiles)
        with patch.object(files_factory.connector_loader, "build_client", return_value=("onedrive-client", None)) as build:
            result = files_factory.build_files_provider(
                "example", "registration", clients_root=Path(self.tmp.name),
            )
        self.assertEqual(result, "onedrive-client")
        build.assert_called_once_with(
            "onedrive", {"connector": "onedrive", "auth_profile": "microsoft_graph", "site_id": "site-1"},
            auth_profiles=auth_profiles,
        )

    def test_missing_instance_raises_clear_error(self):
        _write_jems_json(self.tmp.name, "jems", {})
        with self.assertRaises(ValueError) as ctx:
            files_factory.build_files_provider("jems", "personal", clients_root=Path(self.tmp.name))
        self.assertIn("personal", str(ctx.exception))

    def test_relative_local_drive_base_path_resolves_under_the_client_directory(self):
        _write_jems_json(self.tmp.name, "jems", {
            "local": {"connector": "local_drive", "base_path": "data"},
        })
        with patch.object(files_factory.connector_loader, "build_client", return_value=("local-client", None)) as build:
            files_factory.build_files_provider("jems", "local", clients_root=Path(self.tmp.name))
        build.assert_called_once_with(
            "local_drive",
            {"connector": "local_drive", "base_path": str(Path(self.tmp.name) / "jems" / "data")},
            auth_profiles=None,
        )

    @unittest.skipUnless(os.name == "nt", "drive-letter paths are Windows-only")
    def test_absolute_local_drive_base_path_is_left_as_is(self):
        _write_jems_json(self.tmp.name, "jems", {
            "local": {"connector": "local_drive", "base_path": "C:/elsewhere/data"},
        })
        with patch.object(files_factory.connector_loader, "build_client", return_value=("local-client", None)) as build:
            files_factory.build_files_provider("jems", "local", clients_root=Path(self.tmp.name))
        build.assert_called_once_with(
            "local_drive", {"connector": "local_drive", "base_path": "C:/elsewhere/data"},
            auth_profiles=None,
        )


if __name__ == "__main__":
    unittest.main()
