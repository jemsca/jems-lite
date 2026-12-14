"""Minimal #files adapter for the existing file-format table providers.

All file operations cross the #hub capability boundary. A tables instance
supplies a fixed ``files_route`` alias, which the client's ``tool_requests``
maps to an authorized #files instance.
"""

from __future__ import annotations

import base64
import binascii
from typing import List

from shared.broker.hub_request_client import HubRequestError, request_hub_capability


class HubFilesProvider:
    CAPABILITIES = frozenset({"read_file", "write_file", "list_files", "read_bytes", "write_bytes"})

    def __init__(self, client: str, route: str):
        if not isinstance(route, str) or not route:
            raise ValueError("File-backed tables instances require a configured files_route.")
        self.client = client
        self.route = route

    def _request(self, capability: str, input_data: dict) -> dict:
        return request_hub_capability(
            self.client, "tables", capability, input_data, route=self.route,
        )

    def list_files(self, folder: str = "") -> List[str]:
        result = self._request("files.list_files", {"folder": folder})
        files = result.get("files")
        if not isinstance(files, list) or any(not isinstance(path, str) for path in files):
            raise ValueError("#files returned an invalid file listing.")
        return files

    @staticmethod
    def _split(relative_path: str) -> tuple[str, str]:
        clean = relative_path.replace("\\", "/").strip("/")
        parts = clean.split("/") if clean else []
        if not parts or any(part in (".", "..") for part in parts):
            raise ValueError("File-backed table path must be a non-empty relative path.")
        return "/".join(parts[:-1]), parts[-1]

    def read_bytes(self, relative_path: str) -> bytes:
        folder, filename = self._split(relative_path)
        try:
            result = self._request("files.download_file", {"filename": filename, "folder": folder})
        except HubRequestError as error:
            # Translate #hub's own FILE_NOT_FOUND code back into a real
            # FileNotFoundError - a caller like JsonTableProvider.
            # read_table() already catches that exact exception type to
            # mean "this table has never been written yet", the same way
            # it would against a direct, in-process LocalDriveClient.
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

    def read_file(self, relative_path: str) -> str:
        return self.read_bytes(relative_path).decode("utf-8")

    def write_bytes(self, relative_path: str, content: bytes, content_type: str = "application/octet-stream"):
        folder, filename = self._split(relative_path)
        result = self._request("files.upload_file", {
            "filename": filename,
            "folder": folder,
            "content_type": content_type,
            "content_base64": base64.b64encode(content).decode("ascii"),
        })
        file_id = result.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            raise ValueError("#files returned no file id after upload.")
        return file_id

    def write_file(self, relative_path: str, content: str):
        return self.write_bytes(relative_path, content.encode("utf-8"), "text/plain; charset=utf-8")
