"""Minimal #files adapter for #photos' own file-format providers (`providers/excel/excel_photos_client.py`, `providers/local/ local_photos_client.py`)."""

from __future__ import annotations

import base64
import binascii
from typing import Dict, List, Optional

from shared.broker.hub_request_client import HubRequestError, request_hub_capability


class HubFilesProvider:
    CAPABILITIES = frozenset({"list_files", "read_bytes", "sweep_new_files", "find_duplicate_groups"})

    def __init__(self, client: str, route: str):
        if not isinstance(route, str) or not route:
            raise ValueError("File-backed photos instances require a configured files_route.")
        self.client = client
        self.route = route

    def _request(self, capability: str, input_data: dict) -> dict:
        return request_hub_capability(self.client, "photos", capability, input_data, route=self.route)

    def list_files(self, folder: str = "") -> List[str]:
        result = self._request("files.list_files", {"folder": folder})
        files = result.get("files")
        if not isinstance(files, list) or any(not isinstance(path, str) for path in files):
            raise ValueError("#files returned an invalid file listing.")
        return files

    def read_bytes(self, filename: str, folder: str = "") -> bytes:
        try:
            result = self._request("files.download_file", {"filename": filename, "folder": folder})
        except HubRequestError as error:
            # Translate #hub's own FILE_NOT_FOUND code back into a real
            # FileNotFoundError - excel_photos_client.py's own callers
            # already expect that exact exception type, the same way they
            # would against a direct, in-process local file read.
            if error.code == "FILE_NOT_FOUND":
                raise FileNotFoundError(str(error)) from error
            raise
        encoded = result.get("content_base64")
        if not isinstance(encoded, str):
            raise ValueError("#files returned no file content.")
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("#files returned invalid base64 file content.") from error

    def sweep_new_files(self, folder: str = "", since: Optional[str] = None) -> List[dict]:
        input_data = {"folder": folder}
        if since is not None:
            input_data["since"] = since
        result = self._request("files.sweep_new_files", input_data)
        files = result.get("files")
        if not isinstance(files, list) or any(not isinstance(entry, dict) for entry in files):
            raise ValueError("#files returned an invalid sweep result.")
        return files

    def find_duplicate_groups(self, folder: str = "") -> Dict[str, List[str]]:
        result = self._request("files.find_duplicate_groups", {"folder": folder})
        groups = result.get("groups")
        if not isinstance(groups, dict) or any(
            not isinstance(paths, list) or any(not isinstance(p, str) for p in paths)
            for paths in groups.values()
        ):
            raise ValueError("#files returned an invalid duplicate-groups result.")
        return groups
