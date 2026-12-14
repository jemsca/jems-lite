"""calendar_invite.py - a minimal, dependency-free iCalendar (RFC 5545)
VEVENT parser, just enough to pull the fields handle_event() needs to
create a #calendar event (SUMMARY/DTSTART/DTEND/LOCATION/DESCRIPTION) out
of a message's own .ics/text-calendar attachment. Deliberately narrow -
not a general iCalendar library (no RRULE, no timezone database, no
VALARM/VTIMEZONE handling) - the real need here is "does this attachment
describe one event, and if so what are its bare facts," not full
calendar interchange."""

from __future__ import annotations

import re
from typing import Dict, Optional

_LINE_RE = re.compile(r"^([A-Z0-9-]+)(;[^:]*)?:(.*)$")


def _unfold(text: str) -> list:
    """RFC 5545 line-folding: a continuation line starts with a single
    space or tab and is joined onto the previous line verbatim."""
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    for line in lines:
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _to_iso(value: str) -> tuple:
    """(iso_value, all_day) - a bare DATE (8 digits) becomes YYYY-MM-DD
    with all_day=True; a DATE-TIME (...T...) becomes YYYY-MM-DDTHH:MM:SS[Z]
    with all_day=False. Any trailing 'Z' (UTC) is preserved verbatim."""
    value = value.strip()
    if "T" not in value:
        return f"{value[0:4]}-{value[4:6]}-{value[6:8]}", True
    date_part, time_part = value.split("T", 1)
    zulu = time_part.endswith("Z")
    time_part = time_part.rstrip("Z")
    iso = f"{date_part[0:4]}-{date_part[4:6]}-{date_part[6:8]}T{time_part[0:2]}:{time_part[2:4]}:{time_part[4:6]}"
    return (iso + "Z" if zulu else iso), False


def parse_event(content: bytes) -> Optional[Dict[str, object]]:
    """The first VEVENT block's own summary/start/end/location/description,
    or None when `content` has no VEVENT at all (not a real invite, or a
    VCALENDAR with only VTIMEZONE/VFREEBUSY components - no event to
    create). A VCALENDAR with multiple VEVENTs (a recurring series'
    exceptions, a multi-day agenda) only returns the first - the real
    stated need is "one event from one attachment," not a full series
    import."""
    try:
        text = content.decode("utf-8", errors="replace")
    except Exception:
        return None
    fields: Dict[str, str] = {}
    in_event = False
    for line in _unfold(text):
        stripped = line.strip()
        if stripped == "BEGIN:VEVENT":
            if in_event:
                break  # already finished the first VEVENT
            in_event = True
            continue
        if stripped == "END:VEVENT":
            if in_event:
                break
            continue
        if not in_event:
            continue
        match = _LINE_RE.match(stripped)
        if not match:
            continue
        name, _params, value = match.groups()
        if name in ("SUMMARY", "DTSTART", "DTEND", "LOCATION", "DESCRIPTION") and name not in fields:
            fields[name] = value.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").strip()
    if "DTSTART" not in fields:
        return None
    start, all_day = _to_iso(fields["DTSTART"])
    end = _to_iso(fields["DTEND"])[0] if "DTEND" in fields else start
    return {
        "summary": fields.get("SUMMARY", "(no title)"),
        "start": start,
        "end": end,
        "all_day": all_day,
        "location": fields.get("LOCATION", ""),
        "description": fields.get("DESCRIPTION", ""),
    }
