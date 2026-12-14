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
            HubFilesProvider("acme", None)
        with self.assertRaises(ValueError):
            HubFilesProvider("acme", "")


class TestReadBytes(unittest.TestCase):
    def test_reads_and_decodes_content(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch(
            "hub_files_provider.request_hub_capability",
            return_value={"content_base64": base64.b64encode(b"hello").decode("ascii")},
        ) as mock_request:
            self.assertEqual(provider.read_bytes("metadata.xlsx"), b"hello")
        mock_request.assert_called_once_with(
            "acme", "photos", "files.download_file",
            {"filename": "metadata.xlsx", "folder": ""}, route="family_photos",
        )

    def test_translates_file_not_found_code_into_a_real_exception(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("FILE_NOT_FOUND", "no such file"),
        ):
            with self.assertRaises(FileNotFoundError):
                provider.read_bytes("metadata.xlsx")

    def test_other_hub_errors_are_not_translated(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("INVALID_CALLER", "not allowed"),
        ):
            with self.assertRaises(HubRequestError):
                provider.read_bytes("metadata.xlsx")


class TestListFiles(unittest.TestCase):
    def test_lists_through_the_hub(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch(
            "hub_files_provider.request_hub_capability",
            return_value={"files": ["a.jpg", "b.jpg"]},
        ) as mock_request:
            self.assertEqual(provider.list_files("photos"), ["a.jpg", "b.jpg"])
        mock_request.assert_called_once_with(
            "acme", "photos", "files.list_files", {"folder": "photos"}, route="family_photos",
        )

    def test_invalid_listing_raises(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch("hub_files_provider.request_hub_capability", return_value={"files": "not-a-list"}):
            with self.assertRaises(ValueError):
                provider.list_files()


class TestSweepNewFiles(unittest.TestCase):
    def test_sweeps_through_the_hub(self):
        provider = HubFilesProvider("acme", "family_photos")
        entries = [{"path": "a.jpg", "created_at": "2026-10-20T00:00:00Z"}]
        with patch(
            "hub_files_provider.request_hub_capability", return_value={"files": entries},
        ) as mock_request:
            self.assertEqual(provider.sweep_new_files("shutterfly", since="2026-10-01T00:00:00Z"), entries)
        mock_request.assert_called_once_with(
            "acme", "photos", "files.sweep_new_files",
            {"folder": "shutterfly", "since": "2026-10-01T00:00:00Z"}, route="family_photos",
        )

    def test_since_omitted_when_none(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch(
            "hub_files_provider.request_hub_capability", return_value={"files": []},
        ) as mock_request:
            provider.sweep_new_files("shutterfly")
        mock_request.assert_called_once_with(
            "acme", "photos", "files.sweep_new_files", {"folder": "shutterfly"}, route="family_photos",
        )

    def test_invalid_result_raises(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch("hub_files_provider.request_hub_capability", return_value={"files": "not-a-list"}):
            with self.assertRaises(ValueError):
                provider.sweep_new_files()


class TestFindDuplicateGroups(unittest.TestCase):
    def test_finds_through_the_hub(self):
        provider = HubFilesProvider("acme", "family_photos")
        groups = {"abc123": ["a.jpg", "b.jpg"]}
        with patch(
            "hub_files_provider.request_hub_capability", return_value={"groups": groups},
        ) as mock_request:
            self.assertEqual(provider.find_duplicate_groups("shutterfly"), groups)
        mock_request.assert_called_once_with(
            "acme", "photos", "files.find_duplicate_groups", {"folder": "shutterfly"}, route="family_photos",
        )

    def test_invalid_result_raises(self):
        provider = HubFilesProvider("acme", "family_photos")
        with patch("hub_files_provider.request_hub_capability", return_value={"groups": "not-a-dict"}):
            with self.assertRaises(ValueError):
                provider.find_duplicate_groups()


if __name__ == "__main__":
    unittest.main()
