"""Offline tests for hub_files_provider.py - mocks request_hub_capability
entirely, never calls a real hub process. Mirrors tools/tables/test_
hub_files_provider.py's own shape."""

import base64
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))

from hub_files_provider import HubFilesProvider  # noqa: E402
from shared.broker.hub_request_client import HubRequestError  # noqa: E402


class TestInit(unittest.TestCase):
    def test_requires_a_non_empty_route(self):
        with self.assertRaises(ValueError):
            HubFilesProvider("example", None)
        with self.assertRaises(ValueError):
            HubFilesProvider("example", "")


class TestReadFile(unittest.TestCase):
    def test_reads_and_decodes_text(self):
        provider = HubFilesProvider("example", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            return_value={"content_base64": base64.b64encode(b"# board\n").decode("ascii")},
        ) as mock_request:
            self.assertEqual(provider.read_file("registrar_tasks_snapshot.md"), "# board\n")
        mock_request.assert_called_once_with(
            "example", "tasks", "files.download_file",
            {"filename": "registrar_tasks_snapshot.md", "folder": ""}, route="local",
        )

    def test_splits_folder_from_a_nested_path(self):
        provider = HubFilesProvider("example", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            return_value={"content_base64": base64.b64encode(b"x").decode("ascii")},
        ) as mock_request:
            provider.read_file("boards/registrar.md")
        mock_request.assert_called_once_with(
            "example", "tasks", "files.download_file",
            {"filename": "registrar.md", "folder": "boards"}, route="local",
        )

    def test_translates_file_not_found_code_into_a_real_exception(self):
        provider = HubFilesProvider("example", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("FILE_NOT_FOUND", "no such file"),
        ):
            with self.assertRaises(FileNotFoundError):
                provider.read_file("registrar_tasks_snapshot.md")

    def test_other_hub_errors_are_not_translated(self):
        provider = HubFilesProvider("example", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("INVALID_CALLER", "not allowed"),
        ):
            with self.assertRaises(HubRequestError):
                provider.read_file("registrar_tasks_snapshot.md")

    def test_rejects_an_empty_path(self):
        provider = HubFilesProvider("example", "local")
        with self.assertRaises(ValueError):
            provider.read_file("")

    def test_rejects_a_path_escaping_the_folder(self):
        provider = HubFilesProvider("example", "local")
        with self.assertRaises(ValueError):
            provider.read_file("../secrets.md")


class TestWriteFile(unittest.TestCase):
    def test_encodes_and_writes_text(self):
        provider = HubFilesProvider("example", "local")
        with patch(
            "hub_files_provider.request_hub_capability", return_value={"path": "registrar_tasks_snapshot.md"},
        ) as mock_request:
            provider.write_file("registrar_tasks_snapshot.md", "# board\n")
        mock_request.assert_called_once_with(
            "example", "tasks", "files.upload_file",
            {
                "filename": "registrar_tasks_snapshot.md", "folder": "",
                "content_type": "text/markdown; charset=utf-8",
                "content_base64": base64.b64encode(b"# board\n").decode("ascii"),
            },
            route="local",
        )


if __name__ == "__main__":
    unittest.main()
