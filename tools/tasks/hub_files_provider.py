"""Minimal #files adapter for #tasks' own `markdown` provider (`providers/markdown/markdown_client.py`, via `raw_file.RawFile`)."""

from __future__ import annotations

import base64

from shared.broker.hub_request_client import HubRequestError, request_hub_capability


class HubFilesProvider:
    CAPABILITIES = frozenset({"read_file", "write_file"})

    def __init__(self, client: str, route: str):
        if not isinstance(route, str) or not route:
            raise ValueError("A markdown context's files_instance must be a non-empty string.")
        self.client = client
        self.route = route

    def _request(self, capability: str, input_data: dict) -> dict:
        return request_hub_capability(self.client, "tasks", capability, input_data, route=self.route)

    @staticmethod
    def _split(relative_path: str) -> tuple[str, str]:
        clean = relative_path.replace("\\", "/").strip("/")
        parts = clean.split("/") if clean else []
        if not parts or any(part in (".", "..") for part in parts):
            raise ValueError("A markdown context's file_path must be a non-empty relative path.")
        return "/".join(parts[:-1]), parts[-1]

    def read_file(self, relative_path: str) -> str:
        folder, filename = self._split(relative_path)
        try:
            result = self._request("files.download_file", {"filename": filename, "folder": folder})
        except HubRequestError as error:
            if error.code == "FILE_NOT_FOUND":
                raise FileNotFoundError(str(error)) from error
            raise
        content_base64 = result.get("content_base64")
        if not isinstance(content_base64, str):
            raise ValueError("#files returned no file content.")
        return base64.b64decode(content_base64, validate=True).decode("utf-8")

    def write_file(self, relative_path: str, content: str) -> None:
        folder, filename = self._split(relative_path)
        self._request("files.upload_file", {
            "filename": filename,
            "folder": folder,
            "content_type": "text/markdown; charset=utf-8",
            "content_base64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        })
