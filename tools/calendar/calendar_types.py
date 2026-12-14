"""Provider-neutral calendar event shape - extracted from google_calendar_client.py once a second real provider (Outlook) needed the exact same type, rather than each provider defining its own and request_handler.py's _event_dict() having to special-case either."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

_TWO_LETTER_TO_GRAPH_DAY = {
    "MO": "monday", "TU": "tuesday", "WE": "wednesday", "TH": "thursday",
    "FR": "friday", "SA": "saturday", "SU": "sunday",
}
_GRAPH_DAY_TO_TWO_LETTER = {v: k for k, v in _TWO_LETTER_TO_GRAPH_DAY.items()}
_GRAPH_PATTERN_TYPE = {
    "DAILY": "daily", "WEEKLY": "weekly", "MONTHLY": "absoluteMonthly", "YEARLY": "absoluteYearly",
}
_GRAPH_PATTERN_TYPE_FROM = {v: k for k, v in _GRAPH_PATTERN_TYPE.items()}


def recurrence_to_google(recurrence: Dict[str, Any]) -> List[str]:
    """One client's own neutral recurrence dict -> Google's own
    `event["recurrence"]` list (a single RRULE string - no EXDATE/RDATE).
    RRULE's own default (no BYMONTHDAY/BYMONTH given) already recurs on
    the same day-of-month/month as the event's own start, so MONTHLY/
    YEARLY need nothing extra here the way Graph's structured shape does."""
    parts = [f"FREQ={recurrence['freq']}"]
    interval = recurrence.get("interval", 1)
    if interval and interval != 1:
        parts.append(f"INTERVAL={interval}")
    if recurrence.get("by_day"):
        parts.append("BYDAY=" + ",".join(recurrence["by_day"]))
    if recurrence.get("count"):
        parts.append(f"COUNT={recurrence['count']}")
    elif recurrence.get("until"):
        parts.append(f"UNTIL={recurrence['until'].replace('-', '').replace(':', '')}")
    return ["RRULE:" + ";".join(parts)]


def recurrence_from_google(raw_recurrence: Optional[List[str]]) -> Optional[Dict[str, Any]]:
    """The reverse of `recurrence_to_google` - None when there's no RRULE
    line at all (an EXDATE/RDATE-only list, or no recurrence)."""
    for line in raw_recurrence or []:
        if not line.startswith("RRULE:"):
            continue
        fields: Dict[str, str] = dict(
            pair.split("=", 1) for pair in line[len("RRULE:"):].split(";") if "=" in pair
        )
        recurrence: Dict[str, Any] = {"freq": fields["FREQ"], "interval": int(fields.get("INTERVAL", 1))}
        if fields.get("BYDAY"):
            recurrence["by_day"] = fields["BYDAY"].split(",")
        if fields.get("COUNT"):
            recurrence["count"] = int(fields["COUNT"])
        elif fields.get("UNTIL"):
            recurrence["until"] = fields["UNTIL"]
        return recurrence
    return None


def recurrence_to_graph(recurrence: Dict[str, Any], start: str) -> Dict[str, Any]:
    """One client's own neutral recurrence dict -> Graph's own structured
    `event["recurrence"]` object. Graph requires an explicit `dayOfMonth`/
    `month`/`daysOfWeek` rather than inferring them from the event's own
    start the way Google's RRULE does, so they're derived from `start`
    (an ISO 8601 date or dateTime) here."""
    start_date = start[:10]
    freq = recurrence["freq"]
    interval = recurrence.get("interval", 1)
    pattern: Dict[str, Any] = {"type": _GRAPH_PATTERN_TYPE[freq], "interval": interval}
    if freq == "WEEKLY":
        by_day = recurrence.get("by_day") or [_day_of_week_two_letter(start_date)]
        pattern["daysOfWeek"] = [_TWO_LETTER_TO_GRAPH_DAY[code] for code in by_day]
    elif freq == "MONTHLY":
        pattern["dayOfMonth"] = int(start_date[8:10])
    elif freq == "YEARLY":
        pattern["dayOfMonth"] = int(start_date[8:10])
        pattern["month"] = int(start_date[5:7])

    if recurrence.get("count"):
        range_ = {"type": "numbered", "startDate": start_date, "numberOfOccurrences": recurrence["count"]}
    elif recurrence.get("until"):
        range_ = {"type": "endDate", "startDate": start_date, "endDate": recurrence["until"][:10]}
    else:
        range_ = {"type": "noEnd", "startDate": start_date}
    return {"pattern": pattern, "range": range_}


def recurrence_from_graph(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The reverse of `recurrence_to_graph`."""
    if not raw:
        return None
    pattern = raw.get("pattern", {}) or {}
    range_ = raw.get("range", {}) or {}
    recurrence: Dict[str, Any] = {
        "freq": _GRAPH_PATTERN_TYPE_FROM[pattern["type"]],
        "interval": pattern.get("interval", 1),
    }
    if pattern.get("daysOfWeek"):
        recurrence["by_day"] = [_GRAPH_DAY_TO_TWO_LETTER[d] for d in pattern["daysOfWeek"]]
    if range_.get("type") == "numbered":
        recurrence["count"] = range_.get("numberOfOccurrences")
    elif range_.get("type") == "endDate":
        recurrence["until"] = range_.get("endDate")
    return recurrence


def _day_of_week_two_letter(iso_date: str) -> str:
    import datetime
    codes = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
    return codes[datetime.date.fromisoformat(iso_date).weekday()]


_RESOURCES_MARKER = "\n---jems:resources---\n"


def embed_resources(description: str, resources: List[Dict[str, str]]) -> str:
    """Neutral `resources` shape -> a reserved, machine-parseable block
    appended to `description` - no provider here has a native resource-
    booking concept at the tier these connectors use (Google/Outlook
    consumer calendars), same "neutral shape, provider-owned translation"
    split as recurrence, except the translation target is a description
    marker instead of a provider-native field. Idempotent: strips any
    existing marker block first, so re-embedding on update never grows
    a repeated tail."""
    base = (description or "").split(_RESOURCES_MARKER, 1)[0]
    if not resources:
        return base
    return base + _RESOURCES_MARKER + json.dumps(resources, ensure_ascii=False)


def extract_resources(raw_description: str) -> Tuple[List[Dict[str, str]], str]:
    """Reverse of `embed_resources` - malformed or missing JSON after the
    marker is treated as "no resources", never raised, since a provider-
    sourced description is untrusted input."""
    parts = (raw_description or "").split(_RESOURCES_MARKER, 1)
    if len(parts) != 2:
        return [], raw_description or ""
    base, tail = parts
    try:
        parsed = json.loads(tail)
    except ValueError:
        return [], raw_description or ""
    if not isinstance(parsed, list) or any(not isinstance(item, dict) for item in parsed):
        return [], raw_description or ""
    return parsed, base


@dataclass
class CalendarEvent:
    """The subset of a calendar event every provider here actually
    exposes - not a full mirror of either API's own schema. `start`/`end`
    stay as whatever ISO 8601 string the provider gave (a bare date for
    an all-day event, a full dateTime otherwise) rather than being parsed
    into a single normalized type - `all_day` is the signal a caller
    checks to know which shape it's holding."""

    id: str
    summary: str
    start: str
    end: str
    all_day: bool
    location: str = ""
    description: str = ""
    attendees: List[str] = field(default_factory=list)
    # Non-empty only for one EXPANDED INSTANCE of a recurring series - the
    # id of that series' own master event, needed to later distinguish
    # "delete this one instance" from "delete the whole series" per
    # docs/ARCHITECTURE.md's own note on why `delete` isn't a single verb
    # here. Google's own `recurringEventId`; Outlook's own `seriesMasterId`.
    recurring_event_id: str = ""
    # Non-None only on a recurring series' own MASTER event (never on one
    # of its expanded instances, which carry `recurring_event_id` instead) -
    # see this module's own recurrence_to_google/recurrence_to_graph for
    # the neutral {freq, interval, count, until, by_day} shape.
    recurrence: Optional[Dict[str, Any]] = None
    # Outlook's own native named tags (`categories`) - arbitrarily many per
    # event. Google has no equivalent concept on the event itself (see
    # `color_id` instead); always empty for a Google-sourced event.
    categories: List[str] = field(default_factory=list)
    # Google's own raw `colorId` ("1".."11", a fixed 11-colour palette) -
    # Google's closest equivalent to a "tag," but it's a single COLOUR
    # slot, not a named category, and has no built-in name of its own.
    # A client wanting a neutral "category" concept across both providers
    # configures its own name<->colorId mapping (see google_calendar_client
    # .py's own `category_colors` for how `create_event(categories=...)`
    # uses it); always empty for an Outlook-sourced event.
    color_id: str = ""
    # A jems-side convention, not a native provider concept (see
    # embed_resources/extract_resources above) - each item
    # {"resource_type": str, "code": str}, same shape as #shift's own
    # Resource, deliberately, so #shift's encode/decode needs no renaming
    # layer. Always [] for an event with no resources embedded.
    resources: List[Dict[str, str]] = field(default_factory=list)

    @classmethod
    def from_google_api(cls, raw: Dict[str, Any]) -> "CalendarEvent":
        start_info = raw.get("start", {}) or {}
        end_info = raw.get("end", {}) or {}
        resources, description = extract_resources(raw.get("description", ""))
        return cls(
            id=raw.get("id", ""),
            summary=raw.get("summary", ""),
            start=start_info.get("date") or start_info.get("dateTime", ""),
            end=end_info.get("date") or end_info.get("dateTime", ""),
            all_day="date" in start_info,
            location=raw.get("location", ""),
            description=description,
            attendees=[a["email"] for a in raw.get("attendees", []) if a.get("email")],
            recurring_event_id=raw.get("recurringEventId", ""),
            recurrence=recurrence_from_google(raw.get("recurrence")),
            color_id=raw.get("colorId", ""),
            resources=resources,
        )

    @classmethod
    def from_graph_api(cls, raw: Dict[str, Any]) -> "CalendarEvent":
        start_info = raw.get("start", {}) or {}
        end_info = raw.get("end", {}) or {}
        body = raw.get("body", {}) or {}
        location = raw.get("location", {}) or {}
        resources, description = extract_resources(body.get("content", ""))
        return cls(
            id=raw.get("id", ""),
            summary=raw.get("subject", ""),
            start=start_info.get("dateTime", ""),
            end=end_info.get("dateTime", ""),
            all_day=bool(raw.get("isAllDay", False)),
            location=location.get("displayName", ""),
            description=description,
            attendees=[
                a["emailAddress"]["address"] for a in raw.get("attendees", [])
                if a.get("emailAddress", {}).get("address")
            ],
            recurring_event_id=raw.get("seriesMasterId") or "",
            recurrence=recurrence_from_graph(raw.get("recurrence")),
            categories=list(raw.get("categories") or []),
            resources=resources,
        )


@dataclass
class CreateEventResult:
    event: CalendarEvent
    duplicate: bool = False
