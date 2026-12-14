
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

_JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
HUB_CLI = _JEMS_ROOT / "cli.py"
if str(_JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(_JEMS_ROOT))

from shared.broker import request_broker  # noqa: E402


class HubRequestError(RuntimeError):
    """Raised when the hub rejects a request or its response is invalid."""


def request_hub_capability(
    client: str,
    capability: str,
    route: str,
    input_data: Dict[str, Any],
    *,
    timeout: float = 75,
) -> Dict[str, Any]:
    request_id = str(uuid.uuid4())
    request = {
        "protocol": "jems.request.v1",
        "request_id": request_id,
        "client": client,
        "caller": "go",
        "capability": capability,
        "route": route,
        "input": input_data,
    }
    try:
        response = request_broker.handle_request(request)
    except Exception as exc:  # noqa: BLE001 - mirrors the old subprocess-crash path
        raise HubRequestError(f"Hub request {capability!r} failed: {type(exc).__name__}: {exc}") from exc
    if (
        not isinstance(response, dict)
        or response.get("protocol") != "jems.response.v1"
        or response.get("request_id") != request_id
        or response.get("status") not in {"succeeded", "rejected", "failed"}
    ):
        raise HubRequestError(f"Hub request {capability!r} returned an invalid response envelope.")
    if response["status"] != "succeeded":
        error: Optional[dict] = response.get("error")
        if not isinstance(error, dict):
            raise HubRequestError(f"Hub request {capability!r} failed without a structured error.")
        code = error.get("code", "UNKNOWN_ERROR")
        message = error.get("message", "No error message provided.")
        raise HubRequestError(f"Hub request {capability!r} {response['status']}: {code}: {message}")
    result = response.get("result")
    if not isinstance(result, dict):
        raise HubRequestError(f"Hub request {capability!r} returned a non-object result.")
    return result
