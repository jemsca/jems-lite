"""JSON-stdio handler template for a new tool's hub-routed capabilities.

Copy this directory to `tools/<name>/`, set TOOL, and add the tool's own
capabilities to _RUNNERS and to requests/manifest.json (see
docs/topics/hub-capabilities.md). Keep the `<tool>.health` dispatch: every
tool answers its own health check, before its other capability checks, with
configuration and secret names only, never a value
(shared/broker/tool_health.py). manifest_entries.json holds the matching
manifest entry to copy.

Same envelope/validation shape #timer's own request_handler.py uses.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
sys.path.insert(0, str(_JEMS_ROOT))

from shared.broker import tool_health  # noqa: E402

TOOL = "template"  # rename to the new tool's name
TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_ENVELOPE_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_KEYS = {"idempotency_key", "route"}

# The tool's own capabilities: "<tool>.<operation>": runner(input, client, instance) -> result.
_RUNNERS: dict = {}


def _response(request_id: Optional[str], status: str, result=None, error=None) -> dict:
    value = {"protocol": "jems.response.v1", "request_id": request_id, "status": status}
    value["result" if status == "succeeded" else "error"] = result if status == "succeeded" else error
    return value


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code, "message": message, "retryable": False,
    })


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
    instance = target_instance or os.environ.get(TARGET_INSTANCE_ENV)
    if request["capability"] == f"{TOOL}.health":  # the status panel's cheap check (shared/broker/tool_health.py)
        return tool_health.respond(request_id, request, TOOL, instance, _response, _reject)
    capability = request["capability"]
    if capability not in _RUNNERS:
        return _reject(request_id, "UNKNOWN_CAPABILITY", "This handler does not expose the requested capability.")
    if not isinstance(request["input"], dict):
        return _reject(request_id, "INVALID_INPUT", "Request input must be an object.")
    if not isinstance(instance, str) or not _IDENTIFIER_RE.fullmatch(instance):
        return _reject(request_id, "INVALID_TARGET", "The hub did not provide a valid target instance.")
    try:
        result = _RUNNERS[capability](request["input"], request["client"], instance)
    except (LookupError, PermissionError, ValueError) as error:
        return _reject(request_id, "OPERATION_REJECTED", str(error))
    except Exception as error:
        print(f"{TOOL} request failed: {type(error).__name__}: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "OPERATION_FAILED", "message": f"The {TOOL} operation failed.",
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
