"""Offline tests for hub_files_provider.py - mocks request_hub_capability
entirely, never calls a real hub process."""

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


class TestReadBytes(unittest.TestCase):
    def test_reads_and_decodes_content(self):
        provider = HubFilesProvider("acme", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            return_value={"content_base64": base64.b64encode(b"hello").decode("ascii")},
        ):
            self.assertEqual(provider.read_bytes("a.json"), b"hello")

    def test_translates_file_not_found_code_into_a_real_exception(self):
        provider = HubFilesProvider("acme", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("FILE_NOT_FOUND", "no such file"),
        ):
            with self.assertRaises(FileNotFoundError):
                provider.read_bytes("corrections.json")

    def test_other_hub_errors_are_not_translated(self):
        provider = HubFilesProvider("acme", "local")
        with patch(
            "hub_files_provider.request_hub_capability",
            side_effect=HubRequestError("INVALID_CALLER", "not allowed"),
        ):
            with self.assertRaises(HubRequestError):
                provider.read_bytes("a.json")


if __name__ == "__main__":
    unittest.main()
