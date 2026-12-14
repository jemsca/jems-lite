"""JSON-stdio handler for configured #files storage requests."""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

from files_factory import build_files_provider

CONVERSION_ROOT = Path(__file__).resolve().parent / "conversion" / "markdown_docx"
ONENOTE_CONVERSION_ROOT = Path(__file__).resolve().parent / "conversion" / "markdown_onenote"
PDF_FORM_CONVERSION_ROOT = Path(__file__).resolve().parent / "conversion" / "pdf_form"

# Each conversion is imported the first time its capability runs, so a
# deployment without a converter's files or libraries still serves the rest.
# A module-level __getattr__ keeps the names patchable by tests; calls go
# through _lazy() so a patch wins.
_LAZY = {
    "convert_markdown_to_docx": (CONVERSION_ROOT, "markdown_docx"),
    "convert_markdown_to_onenote": (ONENOTE_CONVERSION_ROOT, "markdown_onenote"),
    "fill_pdf_form": (PDF_FORM_CONVERSION_ROOT, "pdf_form"),
}


def __getattr__(name: str):
    spec = _LAZY.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    folder, module_name = spec
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def _lazy(name: str):
    return getattr(sys.modules[__name__], name)

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_ENVELOPE_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_KEYS = {"idempotency_key", "route"}
_CAPABILITIES = {
    "files.list_files", "files.upload_file", "files.download_file", "files.delete_file",
    "files.convert_markdown_to_docx",
    "files.convert_markdown_to_onenote",
    "files.fill_pdf_form",
    "files.create_folder", "files.move_folder", "files.copy_folder", "files.delete_folder",
    "files.rename_file",
    "files.sweep_new_files", "files.find_duplicate_groups",
}
_CALLERS = {"go", "register"}
_TABLES_CALLER_CAPABILITIES = {
    "files.list_files", "files.download_file", "files.upload_file",
}
_BOOKKEEPING_CALLER_CAPABILITIES = {
    "files.list_files", "files.download_file", "files.upload_file", "files.fill_pdf_form",
    "files.rename_file", "files.delete_file", "files.move_folder", "files.delete_folder",
}
_POMOTRAIN_CALLER_CAPABILITIES = {
    "files.list_files", "files.download_file", "files.upload_file",
}
_PHOTOS_CALLER_CAPABILITIES = {
    "files.list_files", "files.download_file",
    "files.sweep_new_files", "files.find_duplicate_groups",
}
_TASKS_CALLER_CAPABILITIES = {
    "files.download_file", "files.upload_file",
}
_ACCOUNTS_CALLER_CAPABILITIES = {
    "files.list_files", "files.download_file", "files.upload_file",
}
_MAX_BASE64_LENGTH = 30_000_000  # ~22 MB decoded
_MAX_MARKDOWN_LENGTH = 2_000_000  # ~2 MB of Markdown text
_MAX_FIELD_VALUES = 200
_MAX_FIELD_NAME_LENGTH = 500
_MAX_FIELD_VALUE_LENGTH = 5000


def _response(request_id: Optional[str], status: str, result=None, error=None) -> dict:
    value = {"protocol": "jems.response.v1", "request_id": request_id, "status": status}
    value["result" if status == "succeeded" else "error"] = result if status == "succeeded" else error
    return value


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code, "message": message, "retryable": False,
    })


def _run(capability: str, data: dict, client: str, instance: str) -> dict:
    if capability == "files.convert_markdown_to_onenote":
        if set(data) != {"markdown"}:
            raise ValueError("OneNote conversion requires markdown only.")
        markdown_text = data["markdown"]
        if (not isinstance(markdown_text, str) or not markdown_text
                or len(markdown_text) > _MAX_MARKDOWN_LENGTH):
            raise ValueError("markdown must be a bounded non-empty string.")
        return {"sections": _lazy("convert_markdown_to_onenote")(markdown_text)}

    if capability == "files.convert_markdown_to_docx":
        required = {"markdown", "template_base64"}
        allowed = required | {"numbered_section_heading"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Conversion requires markdown and template_base64.")
        markdown_text = data["markdown"]
        template_base64 = data["template_base64"]
        if (not isinstance(markdown_text, str) or not markdown_text
                or len(markdown_text) > _MAX_MARKDOWN_LENGTH):
            raise ValueError("markdown must be a bounded non-empty string.")
        if not isinstance(template_base64, str) or len(template_base64) > _MAX_BASE64_LENGTH:
            raise ValueError("template_base64 must be a bounded base64 string.")
        numbered_section_heading = data.get("numbered_section_heading")
        if numbered_section_heading is not None and (
            not isinstance(numbered_section_heading, str) or not numbered_section_heading
            or len(numbered_section_heading) > 200
        ):
            raise ValueError("numbered_section_heading must be a bounded non-empty string.")
        try:
            template_docx = base64.b64decode(template_base64, validate=True)
        except binascii.Error as error:
            raise ValueError("template_base64 is not valid base64.") from error
        docx = _lazy("convert_markdown_to_docx")(
            markdown_text, template_docx, numbered_section_heading=numbered_section_heading,
        )
        return {"docx_base64": base64.b64encode(docx).decode("ascii")}

    if capability == "files.fill_pdf_form":
        required = {"template_base64", "field_values"}
        if not required.issubset(data) or set(data) - required:
            raise ValueError("Filling a PDF form requires template_base64 and field_values.")
        template_base64 = data["template_base64"]
        field_values = data["field_values"]
        if not isinstance(template_base64, str) or len(template_base64) > _MAX_BASE64_LENGTH:
            raise ValueError("template_base64 must be a bounded base64 string.")
        if not isinstance(field_values, dict) or len(field_values) > _MAX_FIELD_VALUES:
            raise ValueError("field_values must be a bounded object.")
        for name, value in field_values.items():
            if not isinstance(name, str) or not name or len(name) > _MAX_FIELD_NAME_LENGTH:
                raise ValueError("Every field_values key must be a bounded non-empty string.")
            if not isinstance(value, str) or len(value) > _MAX_FIELD_VALUE_LENGTH:
                raise ValueError("Every field_values value must be a bounded string.")
        try:
            template_pdf = base64.b64decode(template_base64, validate=True)
        except binascii.Error as error:
            raise ValueError("template_base64 is not valid base64.") from error
        filled_pdf = _lazy("fill_pdf_form")(template_pdf, field_values)
        return {"pdf_base64": base64.b64encode(filled_pdf).decode("ascii")}

    provider = build_files_provider(client, instance)

    if capability == "files.list_files":
        if set(data) - {"folder"}:
            raise ValueError("Listing files accepts an optional folder only.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        return {"files": provider.list_files(folder)}

    if capability == "files.sweep_new_files":
        if set(data) - {"folder", "since"}:
            raise ValueError("Sweeping for new files accepts an optional folder/since only.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        since = data.get("since")
        if since is not None and not isinstance(since, str):
            raise ValueError("since must be a string.")
        if "sweep_new_files" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support sweeping for new files.")
        return {"files": provider.sweep_new_files(folder, since=since)}

    if capability == "files.find_duplicate_groups":
        if set(data) - {"folder"}:
            raise ValueError("Finding duplicate groups accepts an optional folder only.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        if "find_duplicate_groups" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support finding duplicate groups.")
        return {"groups": provider.find_duplicate_groups(folder)}

    if capability == "files.download_file":
        required = {"filename"}
        allowed = required | {"folder"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Download requires filename and an optional folder.")
        filename = data["filename"]
        if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
                or "/" in filename or "\\" in filename):
            raise ValueError("Download requires a valid bare filename.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        if "read_bytes" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support downloading.")
        relative_path = f"{folder.strip('/')}/{filename}".strip("/")
        content = provider.read_bytes(relative_path)
        return {"path": relative_path, "content_base64": base64.b64encode(content).decode("ascii")}

    if capability == "files.upload_file":
        required = {"filename", "content_base64"}
        allowed = required | {"folder", "content_type"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Upload requires filename and content_base64.")
        filename = data["filename"]
        content_base64 = data["content_base64"]
        if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
                or "/" in filename or "\\" in filename
                or not isinstance(content_base64, str) or len(content_base64) > _MAX_BASE64_LENGTH):
            raise ValueError("Upload requires a valid bare filename and bounded content_base64.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        content_type = data.get("content_type", "application/octet-stream")
        if not isinstance(content_type, str):
            raise ValueError("content_type must be a string.")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except binascii.Error as error:
            raise ValueError("content_base64 is not valid base64.") from error
        relative_path = f"{folder.strip('/')}/{filename}".strip("/")
        duplicate = None
        if "find_duplicate" in getattr(provider, "CAPABILITIES", set()):
            duplicate = provider.find_duplicate(folder, content)
        if duplicate is not None:
            return {"file_id": duplicate["id"], "path": relative_path, "duplicate": True}
        file_id = provider.write_bytes(relative_path, content, content_type)
        return {"file_id": file_id, "path": relative_path, "duplicate": False}

    if capability == "files.delete_file":
        required = {"filename"}
        allowed = required | {"folder"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Delete requires filename and an optional folder.")
        filename = data["filename"]
        if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
                or "/" in filename or "\\" in filename):
            raise ValueError("Delete requires a valid bare filename.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        if "delete_file" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support deleting files.")
        relative_path = f"{folder.strip('/')}/{filename}".strip("/")
        provider.delete_file(relative_path)
        return {"path": relative_path}

    if capability == "files.rename_file":
        required = {"filename", "new_filename"}
        allowed = required | {"folder"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Rename requires filename, new_filename, and an optional folder.")
        filename = data["filename"]
        new_filename = data["new_filename"]
        for name in (filename, new_filename):
            if (not isinstance(name, str) or not name.strip() or len(name) > 255
                    or "/" in name or "\\" in name):
                raise ValueError("Rename requires valid bare filenames.")
        folder = data.get("folder", "")
        if not isinstance(folder, str):
            raise ValueError("folder must be a string.")
        if "rename_file" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support renaming files.")
        relative_path = f"{folder.strip('/')}/{filename}".strip("/")
        provider.rename_file(relative_path, new_filename)
        new_relative_path = f"{folder.strip('/')}/{new_filename}".strip("/")
        return {"path": new_relative_path}

    def _folder_arg(name: str) -> str:
        value = data[name]
        if (not isinstance(value, str) or not value.strip() or len(value) > 500
                or value.strip("/") in ("", ".", "..")):
            raise ValueError(f"{name} must be a non-empty, non-root folder path.")
        return value.strip("/")

    if capability == "files.create_folder":
        required = {"folder"}
        if not required.issubset(data) or set(data) - required:
            raise ValueError("Creating a folder requires folder only.")
        folder = _folder_arg("folder")
        if "create_folder" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support creating folders.")
        provider.create_folder(folder)
        return {"folder": folder}

    if capability == "files.delete_folder":
        required = {"folder"}
        if not required.issubset(data) or set(data) - required:
            raise ValueError("Deleting a folder requires folder only.")
        folder = _folder_arg("folder")
        if "delete_folder" not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError("The configured files instance does not support deleting folders.")
        provider.delete_folder(folder)
        return {"folder": folder}

    if capability in ("files.move_folder", "files.copy_folder"):
        required = {"source_folder", "destination_folder"}
        if not required.issubset(data) or set(data) - required:
            raise ValueError("This capability requires source_folder and destination_folder.")
        source = _folder_arg("source_folder")
        destination = _folder_arg("destination_folder")
        method_name = "move_folder" if capability == "files.move_folder" else "copy_folder"
        if method_name not in getattr(provider, "CAPABILITIES", set()):
            raise ValueError(f"The configured files instance does not support {method_name}.")
        getattr(provider, method_name)(source, destination)
        return {"source_folder": source, "destination_folder": destination}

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
    if request["caller"] not in _CALLERS and not (
        request["caller"] == "tables" and capability in _TABLES_CALLER_CAPABILITIES
    ) and not (
        request["caller"] == "bookkeeping" and capability in _BOOKKEEPING_CALLER_CAPABILITIES
    ) and not (
        request["caller"] == "pomotrain" and capability in _POMOTRAIN_CALLER_CAPABILITIES
    ) and not (
        request["caller"] == "photos" and capability in _PHOTOS_CALLER_CAPABILITIES
    ) and not (
        request["caller"] == "tasks" and capability in _TASKS_CALLER_CAPABILITIES
    ) and not (
        request["caller"] == "accounts" and capability in _ACCOUNTS_CALLER_CAPABILITIES
    ):
        return _reject(request_id, "INVALID_CALLER", f"#{request['caller']} is not allowed to call {capability}.")
    if not isinstance(request["input"], dict):
        return _reject(request_id, "INVALID_INPUT", "Request input must be an object.")
    instance = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")
    try:
        result = _run(capability, request["input"], request["client"], instance)
    except FileNotFoundError as error:
        return _reject(request_id, "FILE_NOT_FOUND", str(error))
    except (LookupError, PermissionError, ValueError) as error:
        return _reject(request_id, "OPERATION_REJECTED", str(error))
    except Exception as error:
        print(f"files request failed: {type(error).__name__}: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "OPERATION_FAILED",
            "message": f"The files operation failed: {type(error).__name__}: {error}",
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
