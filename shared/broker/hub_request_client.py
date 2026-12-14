
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Callable, Optional

JEMS_ROOT = next(
    p for p in Path(__file__).resolve().parents
    if (p / "requests" / "manifest.json").exists()
)
HUB_CLI = JEMS_ROOT / "cli.py"
if str(JEMS_ROOT) not in sys.path:
    sys.path.insert(0, str(JEMS_ROOT))

from shared.broker import request_broker  # noqa: E402


class HubRequestError(Exception):
    """A local hub request failed or was rejected."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def request_hub_capability(
    client: str,
    caller: str,
    capability: str,
    input_data: dict,
    route: Optional[str] = None,
    timeout: int = 75,
    actor: Optional[dict] = None,
    via: Optional[dict] = None,
    on_behalf_of: Optional[dict] = None,
    on_event: Optional[Callable[[dict], object]] = None,
) -> dict:
    """Send one request to #hub, in-process."""
    if not client:
        raise HubRequestError(
            "NO_CLIENT",
            "no client specified: pass --client or set the JEMS_CLIENT environment variable",
        )
    request_id = str(uuid.uuid4())
    request = {
        "protocol": "jems.request.v1",
        "request_id": request_id,
        "client": client,
        "caller": caller,
        "capability": capability,
        "input": input_data,
    }
    if route is not None:
        request["route"] = route
    for key, value in (("actor", actor), ("via", via), ("on_behalf_of", on_behalf_of)):
        if value is not None:
            request[key] = value
    try:
        # A plain call stays exactly as before, so nothing that wraps the broker changes.
        response = (request_broker.handle_request(request) if on_event is None
                    else request_broker.handle_request(request, on_event=on_event))
    except Exception as error:  # noqa: BLE001 - mirrors the old subprocess-crash path (HUB_PROCESS_FAILED), never lets an unrelated broker exception reach a caller expecting HubRequestError
        raise HubRequestError(
            "HUB_PROCESS_FAILED", f"Hub request processing failed: {type(error).__name__}: {error}",
        ) from error
    if (
        not isinstance(response, dict)
        or response.get("protocol") != "jems.response.v1"
        or response.get("request_id") != request_id
    ):
        raise HubRequestError("HUB_PROTOCOL_ERROR", "Hub response did not match the request.")
    if response.get("status") != "succeeded":
        error = response.get("error")
        if (
            response.get("status") not in {"rejected", "failed"}
            or not isinstance(error, dict)
            or not isinstance(error.get("code"), str)
            or not isinstance(error.get("message"), str)
        ):
            raise HubRequestError("HUB_PROTOCOL_ERROR", "Hub returned a malformed error response.")
        raise HubRequestError(error["code"], error["message"])
    result = response.get("result")
    if not isinstance(result, dict):
        raise HubRequestError("HUB_PROTOCOL_ERROR", "Hub returned an invalid result.")
    return result
