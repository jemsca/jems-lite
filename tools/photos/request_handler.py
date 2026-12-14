"""JSON-stdio handler for configured Google Photos requests, plus read-only Tropy requests for a client's own real collection."""

from __future__ import annotations

import base64
import binascii
import dataclasses
import importlib
import json
import os
import re
import sys
from typing import Optional

from photos_factory import build_photos_provider

# Each provider factory is imported the first time its connector is used,
# so a client never loads (or needs the files of) providers it doesn't use.
# A module-level __getattr__ keeps the names patchable by tests; calls go
# through _lazy() so a patch wins.
_LAZY_FACTORIES = {
    "build_google_photos_provider": "google_photos_factory",
}


def __getattr__(name: str):
    module_name = _LAZY_FACTORIES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def _lazy(name: str):
    return getattr(sys.modules[__name__], name)

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_ENVELOPE_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_KEYS = {"idempotency_key", "route"}
_GOOGLE_PHOTOS_CAPABILITIES = {"photos.list_media_items", "photos.upload_media_item"}
_TROPY_CAPABILITIES = {"photos.tropy_list_items", "photos.tropy_get_item", "photos.tropy_search_items"}
_CAPABILITIES = _GOOGLE_PHOTOS_CAPABILITIES | _TROPY_CAPABILITIES
_GOOGLE_PHOTOS_CALLERS = {"go", "webapp"}
_TROPY_CALLERS = {"webapp"}
_MAX_BASE64_LENGTH = 100_000_000  # ~75 MB decoded - covers a short phone video, not just a photo
_MAX_TROPY_LIMIT = 1000


def _response(request_id: Optional[str], status: str, result=None, error=None) -> dict:
    value = {"protocol": "jems.response.v1", "request_id": request_id, "status": status}
    value["result" if status == "succeeded" else "error"] = result if status == "succeeded" else error
    return value


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code, "message": message, "retryable": False,
    })


def _media_item_dict(item) -> dict:
    return {
        "id": item.id, "filename": item.filename, "mime_type": item.mime_type,
        "product_url": item.product_url, "description": item.description,
    }


def _tropy_photo_dict(photo) -> dict:
    return dataclasses.asdict(photo)


def _tropy_item_dict(item) -> dict:
    return dataclasses.asdict(item)


def _run(capability: str, data: dict, client: str, instance: str) -> dict:
    if capability in _TROPY_CAPABILITIES:
        provider = build_photos_provider(client, instance)
        from tropy_client import TropyError  # noqa: E402 - path inserted by build_photos_provider() above

        if capability == "photos.tropy_list_items":
            if set(data) - {"limit"}:
                raise ValueError("Listing items accepts an optional limit only.")
            limit = data.get("limit", 100)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= _MAX_TROPY_LIMIT:
                raise ValueError(f"limit must be between 1 and {_MAX_TROPY_LIMIT}.")
            try:
                items = provider.list_items(limit=limit)
            except TropyError as error:
                raise ValueError(str(error)) from error
            return {"items": [_tropy_item_dict(item) for item in items]}

        if capability == "photos.tropy_get_item":
            if set(data) != {"item_id"}:
                raise ValueError("get_item requires an item_id only.")
            item_id = data["item_id"]
            if not isinstance(item_id, int) or isinstance(item_id, bool):
                raise ValueError("item_id must be an integer.")
            try:
                item = provider.get_item(item_id)
            except TropyError as error:
                raise ValueError(str(error)) from error
            return {"item": _tropy_item_dict(item)}

        if capability == "photos.tropy_search_items":
            allowed = {"query", "limit"}
            if not {"query"}.issubset(data) or set(data) - allowed:
                raise ValueError("search_items requires a query and an optional limit.")
            query = data["query"]
            if not isinstance(query, str) or not query.strip() or len(query) > 200:
                raise ValueError("query must be a bounded, non-empty string.")
            limit = data.get("limit", 100)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= _MAX_TROPY_LIMIT:
                raise ValueError(f"limit must be between 1 and {_MAX_TROPY_LIMIT}.")
            try:
                items = provider.search_items(query, limit=limit)
            except TropyError as error:
                raise ValueError(str(error)) from error
            return {"items": [_tropy_item_dict(item) for item in items]}

        raise ValueError("The requested capability is not supported.")

    provider = _lazy("build_google_photos_provider")(client, instance)

    if capability == "photos.list_media_items":
        if set(data) - {"album_id", "max_results"}:
            raise ValueError("Listing media items accepts an optional album_id/max_results only.")
        album_id = data.get("album_id")
        if album_id is not None and (not isinstance(album_id, str) or not album_id.strip()):
            raise ValueError("album_id must be a non-empty string.")
        max_results = data.get("max_results", 100)
        if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= 500:
            raise ValueError("max_results must be between 1 and 500.")
        items = provider.list_media_items(album_id=album_id, max_results=max_results)
        return {"media_items": [_media_item_dict(item) for item in items]}

    if capability == "photos.upload_media_item":
        required = {"filename", "content_base64", "mime_type"}
        allowed = required | {"album_id", "description"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Upload requires filename, content_base64, and mime_type.")
        filename = data["filename"]
        mime_type = data["mime_type"]
        content_base64 = data["content_base64"]
        if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
                or not isinstance(mime_type, str)
                or not (mime_type.startswith("image/") or mime_type.startswith("video/"))
                or not isinstance(content_base64, str) or len(content_base64) > _MAX_BASE64_LENGTH):
            raise ValueError(
                "Upload requires a valid image/video filename, mime_type, and bounded content_base64."
            )
        album_id = data.get("album_id")
        if album_id is not None and (not isinstance(album_id, str) or not album_id.strip()):
            raise ValueError("album_id must be a non-empty string.")
        description = data.get("description", "")
        if not isinstance(description, str):
            raise ValueError("description must be a string.")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except binascii.Error as error:
            raise ValueError("content_base64 is not valid base64.") from error
        result = provider.upload_media_item(
            filename, content, mime_type, album_id=album_id, description=description)
        return {"media_item": _media_item_dict(result.media_item), "duplicate": result.duplicate}

    raise ValueError("The requested capability is not supported.")


def handle_request(request: object, target_instance: Optional[str] = None) -> dict:
    request_id = request.get("request_id") if isinstance(request, dict) else None
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        request_id = None
    if (not isinstance(request, dict) or set(request) - _ENVELOPE_KEYS - _OPTIONAL_KEYS
            or not _ENVELOPE_KEYS.issubset(request)):
        return _reject(request_id, "INVALID_ENVELOPE", "Request envelope has missing or unsupported fields.")
    if request["protocol"] != "jems.request.v1":
        return _reject(request_id, "UNSUPPORTED_PROTOCOL", "Request protocol is not supported.")
    if not isinstance(request_id, str):
        return _reject(None, "INVALID_ENVELOPE", "Request request_id must be a non-empty string.")
    if (not isinstance(request["client"], str) or not _IDENTIFIER_RE.fullmatch(request["client"])
            or not isinstance(request["caller"], str) or not _IDENTIFIER_RE.fullmatch(request["caller"])):
        return _reject(request_id, "INVALID_ENVELOPE", "Client and caller names must be valid tool identifiers.")
    capability = request["capability"]
    if capability not in _CAPABILITIES:
        return _reject(request_id, "UNKNOWN_CAPABILITY", "This handler does not expose the requested capability.")
    allowed_callers = _TROPY_CALLERS if capability in _TROPY_CAPABILITIES else _GOOGLE_PHOTOS_CALLERS
    if request["caller"] not in allowed_callers:
        return _reject(request_id, "INVALID_CALLER", f"#{request['caller']} is not allowed to call {capability}.")
    if not isinstance(request["input"], dict):
        return _reject(request_id, "INVALID_INPUT", "Request input must be an object.")
    instance = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")
    try:
        result = _run(capability, request["input"], request["client"], instance)
    except (LookupError, PermissionError, ValueError) as error:
        return _reject(request_id, "OPERATION_REJECTED", str(error))
    except Exception as error:
        print(f"photos request failed: {type(error).__name__}: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "OPERATION_FAILED",
            "message": f"The photos operation failed: {type(error).__name__}: {error}",
            "retryable": False,
        })
    return _response(request_id, "succeeded", result=result)


def main() -> int:
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError:
        response = _reject(None, "INVALID_JSON", "Request is not valid JSON.")
    else:
        response = handle_request(request)
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
