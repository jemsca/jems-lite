"""JSON-stdio handler for configured calendar requests (Google or Outlook)."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Optional

from calendar_factory import build_calendar_provider

TARGET_INSTANCE_ENV = "JEMS_REQUEST_TARGET_INSTANCE"
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_ENVELOPE_KEYS = {"protocol", "request_id", "client", "caller", "capability", "input"}
_OPTIONAL_KEYS = {"idempotency_key", "route"}
_CAPABILITIES = {
    "calendar.list_events", "calendar.create_event",
    "calendar.update_event", "calendar.delete_event",
}
_CALLERS = {"go", "webapp", "shift"}
_SCHEDULE_CALLER_CAPABILITIES = {"calendar.create_event"}


def _response(request_id: Optional[str], status: str, result=None, error=None) -> dict:
    value = {"protocol": "jems.response.v1", "request_id": request_id, "status": status}
    value["result" if status == "succeeded" else "error"] = result if status == "succeeded" else error
    return value


def _reject(request_id: Optional[str], code: str, message: str) -> dict:
    return _response(request_id, "rejected", error={
        "code": code, "message": message, "retryable": False,
    })


def _event_dict(event) -> dict:
    return {
        "id": event.id, "summary": event.summary, "start": event.start, "end": event.end,
        "all_day": event.all_day, "location": event.location, "description": event.description,
        "attendees": list(event.attendees),
        "recurring_event_id": event.recurring_event_id,
        "recurrence": event.recurrence,
        "categories": list(event.categories),
        "color_id": event.color_id,
        "resources": list(event.resources),
    }


_RECURRENCE_FREQS = {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}
_BY_DAY_CODES = {"MO", "TU", "WE", "TH", "FR", "SA", "SU"}


def _valid_recurrence(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if set(value) - {"freq", "interval", "count", "until", "by_day"} or "freq" not in value:
        return False
    if value["freq"] not in _RECURRENCE_FREQS:
        return False
    if "interval" in value and (
        not isinstance(value["interval"], int) or isinstance(value["interval"], bool) or value["interval"] < 1
    ):
        return False
    if "count" in value and (
        not isinstance(value["count"], int) or isinstance(value["count"], bool) or value["count"] < 1
    ):
        return False
    if "until" in value and (not isinstance(value["until"], str) or not value["until"].strip()):
        return False
    if "count" in value and "until" in value:
        return False
    if "by_day" in value and (
        not isinstance(value["by_day"], list) or not value["by_day"]
        or any(code not in _BY_DAY_CODES for code in value["by_day"])
    ):
        return False
    return True


def _valid_resources(value: object) -> bool:
    return (
        isinstance(value, list) and len(value) <= 10
        and all(
            isinstance(item, dict) and set(item) == {"resource_type", "code"}
            and isinstance(item["resource_type"], str) and item["resource_type"].strip()
            and len(item["resource_type"]) <= 200
            and isinstance(item["code"], str) and item["code"].strip() and len(item["code"]) <= 200
            for item in value
        )
    )


def _run(capability: str, data: dict, client: str, instance: str) -> dict:
    provider = build_calendar_provider(client, instance)

    if capability == "calendar.list_events":
        required = {"start", "end"}
        allowed = required | {"max_results"}
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Listing events requires start and end only.")
        start, end = data["start"], data["end"]
        if not isinstance(start, str) or not start.strip() or not isinstance(end, str) or not end.strip():
            raise ValueError("start and end must be non-empty ISO 8601 strings.")
        max_results = data.get("max_results", 250)
        if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= 2500:
            raise ValueError("max_results must be between 1 and 2500.")
        events = provider.list_events(start, end, max_results=max_results)
        return {"events": [_event_dict(event) for event in events]}

    if capability == "calendar.create_event":
        required = {"summary", "start", "end"}
        allowed = required | {
            "all_day", "location", "description", "attendees", "recurrence", "categories", "resources",
        }
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Creating an event requires summary, start, and end.")
        summary, start, end = data["summary"], data["start"], data["end"]
        if (not isinstance(summary, str) or not summary.strip() or len(summary) > 512
                or not isinstance(start, str) or not start.strip()
                or not isinstance(end, str) or not end.strip()):
            raise ValueError("summary/start/end must be non-empty strings.")
        all_day = data.get("all_day", False)
        if not isinstance(all_day, bool):
            raise ValueError("all_day must be a boolean.")
        location = data.get("location", "")
        description = data.get("description", "")
        if not isinstance(location, str) or not isinstance(description, str):
            raise ValueError("location/description must be strings.")
        attendees = data.get("attendees", [])
        if (not isinstance(attendees, list) or len(attendees) > 50
                or any(not isinstance(email, str) or not email.strip() for email in attendees)):
            raise ValueError("attendees must be a bounded list of non-empty email strings.")
        recurrence = data.get("recurrence")
        if recurrence is not None and not _valid_recurrence(recurrence):
            raise ValueError(
                "recurrence must be {freq: DAILY|WEEKLY|MONTHLY|YEARLY, interval?, "
                "count?-or-until?, by_day?: [MO..SU]}."
            )
        categories = data.get("categories", [])
        if (not isinstance(categories, list) or len(categories) > 20
                or any(not isinstance(name, str) or not name.strip() or len(name) > 100 for name in categories)):
            raise ValueError("categories must be a bounded list of non-empty tag names.")
        resources = data.get("resources", [])
        if not _valid_resources(resources):
            raise ValueError("resources must be a bounded list of {resource_type, code} objects.")
        result = provider.create_event(
            summary, start, end, all_day=all_day, location=location,
            description=description, attendees=attendees,
            recurrence=recurrence, categories=categories, resources=resources)
        return {"event": _event_dict(result.event), "duplicate": result.duplicate}

    if capability == "calendar.update_event":
        required = {"event_id"}
        allowed = required | {
            "summary", "start", "end", "all_day", "location", "description",
            "attendees", "recurrence", "categories", "resources",
        }
        if not required.issubset(data) or set(data) - allowed:
            raise ValueError("Updating an event requires event_id, plus at least one field to change.")
        if len(data) == 1:
            raise ValueError("Updating an event requires at least one field to change.")
        event_id = data["event_id"]
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string.")
        fields = {}
        if "summary" in data:
            summary = data["summary"]
            if not isinstance(summary, str) or not summary.strip() or len(summary) > 512:
                raise ValueError("summary must be a non-empty string.")
            fields["summary"] = summary
        if "start" in data:
            start = data["start"]
            if not isinstance(start, str) or not start.strip():
                raise ValueError("start must be a non-empty string.")
            fields["start"] = start
        if "end" in data:
            end = data["end"]
            if not isinstance(end, str) or not end.strip():
                raise ValueError("end must be a non-empty string.")
            fields["end"] = end
        if "all_day" in data:
            all_day = data["all_day"]
            if not isinstance(all_day, bool):
                raise ValueError("all_day must be a boolean.")
            fields["all_day"] = all_day
        if "location" in data:
            location = data["location"]
            if not isinstance(location, str):
                raise ValueError("location must be a string.")
            fields["location"] = location
        if "description" in data:
            description = data["description"]
            if not isinstance(description, str):
                raise ValueError("description must be a string.")
            fields["description"] = description
        if "attendees" in data:
            attendees = data["attendees"]
            if (not isinstance(attendees, list) or len(attendees) > 50
                    or any(not isinstance(email, str) or not email.strip() for email in attendees)):
                raise ValueError("attendees must be a bounded list of non-empty email strings.")
            fields["attendees"] = attendees
        if "recurrence" in data:
            recurrence = data["recurrence"]
            if recurrence is not None and not _valid_recurrence(recurrence):
                raise ValueError(
                    "recurrence must be {freq: DAILY|WEEKLY|MONTHLY|YEARLY, interval?, "
                    "count?-or-until?, by_day?: [MO..SU]}."
                )
            fields["recurrence"] = recurrence
        if "categories" in data:
            categories = data["categories"]
            if (not isinstance(categories, list) or len(categories) > 20
                    or any(not isinstance(name, str) or not name.strip() or len(name) > 100 for name in categories)):
                raise ValueError("categories must be a bounded list of non-empty tag names.")
            fields["categories"] = categories
        if "resources" in data:
            resources = data["resources"]
            if not _valid_resources(resources):
                raise ValueError("resources must be a bounded list of {resource_type, code} objects.")
            fields["resources"] = resources
        event = provider.update_event(event_id, **fields)
        return {"event": _event_dict(event)}

    if capability == "calendar.delete_event":
        required = {"event_id"}
        if set(data) - required or not required.issubset(data):
            raise ValueError("Deleting an event requires event_id only.")
        event_id = data["event_id"]
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string.")
        provider.delete_event(event_id)
        return {"deleted": True}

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
        request["caller"] == "schedule" and capability in _SCHEDULE_CALLER_CAPABILITIES
    ):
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
        print(f"calendar request failed: {type(error).__name__}: {error}", file=sys.stderr)
        return _response(request_id, "failed", error={
            "code": "OPERATION_FAILED",
            "message": f"The calendar operation failed: {type(error).__name__}: {error}",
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
