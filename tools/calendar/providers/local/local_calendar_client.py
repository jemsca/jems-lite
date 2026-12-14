"""The "local" #calendar provider - events stored as JSON under a client-relative data folder, no external API."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import sys
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from calendar_types import CalendarEvent, CreateEventResult  # noqa: E402

CAPABILITIES = {"list_events", "get_event", "create_event", "update_event", "delete_event"}


class LocalCalendarClient:
    CAPABILITIES = CAPABILITIES

    def __init__(self, base_dir: str, filename: str = "events.json"):
        self.base_dir = Path(base_dir)
        self.path = self.base_dir / filename

    def _read(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        with open(self.path, encoding="utf-8") as f:
            return json.load(f).get("events", [])

    def _write(self, events: List[Dict[str, Any]]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"events": events}, f, indent=2, ensure_ascii=False)
            f.write("\n")

    def list_events(self, start: str, end: str, max_results: Optional[int] = 250) -> List[CalendarEvent]:
        """Every event overlapping [start, end) - a simple string-compare
        window since every stored start/end is already an ISO 8601
        string, sortable lexicographically the same way it sorts
        chronologically."""
        events = [
            CalendarEvent(**row) for row in self._read()
            if row["start"] < end and row["end"] > start
        ]
        events.sort(key=lambda e: e.start)
        return events[:max_results]

    def get_event(self, event_id: str) -> CalendarEvent:
        for row in self._read():
            if row["id"] == event_id:
                return CalendarEvent(**row)
        raise LookupError(f"No event {event_id!r} found.")

    def _find_collision(self, start: str, end: str, location: str) -> Optional[CalendarEvent]:
        for row in self._read():
            if row["start"] == start and row["end"] == end and row.get("location", "") == location:
                return CalendarEvent(**row)
        return None

    def create_event(
        self, summary: str, start: str, end: str, *, all_day: bool = False,
        location: str = "", description: str = "", attendees: Optional[List[str]] = None,
        recurrence: Optional[Dict[str, Any]] = None, categories: Optional[List[str]] = None,
        resources: Optional[List[Dict[str, str]]] = None,
    ) -> CreateEventResult:
        existing = self._find_collision(start, end, location)
        if existing is not None:
            return CreateEventResult(event=existing, duplicate=True)
        event = CalendarEvent(
            id=str(uuid.uuid4()), summary=summary, start=start, end=end, all_day=all_day,
            location=location, description=description, attendees=list(attendees or []),
            recurrence=recurrence, categories=list(categories or []),
            resources=list(resources or []),
        )
        events = self._read()
        events.append(event.__dict__)
        self._write(events)
        return CreateEventResult(event=event, duplicate=False)

    def update_event(self, event_id: str, **fields: Any) -> CalendarEvent:
        events = self._read()
        for row in events:
            if row["id"] == event_id:
                for key, value in fields.items():
                    if value is not None:
                        row[key] = value
                self._write(events)
                return CalendarEvent(**row)
        raise LookupError(f"No event {event_id!r} found.")

    def delete_event(self, event_id: str) -> None:
        events = self._read()
        remaining = [row for row in events if row["id"] != event_id]
        if len(remaining) == len(events):
            raise LookupError(f"No event {event_id!r} found.")
        self._write(remaining)


def build_client_for_instance(instance_cfg: Dict[str, Any]) -> LocalCalendarClient:
    """`base_dir` must already be resolved to an absolute, client-relative
    path by the caller (see calendar_factory.py's own relative-path
    handling, same convention files_factory.py's local_drive base_path
    uses)."""
    return LocalCalendarClient(
        instance_cfg["base_dir"], filename=instance_cfg.get("filename", "events.json"),
    )
