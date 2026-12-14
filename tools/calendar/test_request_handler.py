"""Offline tests for the configured Google Calendar request boundary."""

import unittest
from unittest.mock import MagicMock, patch

import request_handler
from calendar_types import CalendarEvent, CreateEventResult


def envelope(input_data, capability="calendar.list_events", caller="go"):
    return {
        "protocol": "jems.request.v1", "request_id": "request-1",
        "client": "jems", "caller": caller, "capability": capability,
        "input": input_data,
    }


def _event(event_id="e1"):
    return CalendarEvent(id=event_id, summary="Meeting", start="2026-09-25T10:00:00Z",
                          end="2026-09-25T11:00:00Z", all_day=False)


class TestListEvents(unittest.TestCase):
    def test_lists_through_the_configured_provider(self):
        provider = MagicMock()
        provider.list_events.return_value = [_event()]
        with patch.object(request_handler, "build_calendar_provider", return_value=provider) as build:
            response = request_handler.handle_request(
                envelope({"start": "2026-09-01", "end": "2026-09-30"}), "personal",
            )
        build.assert_called_once_with("jems", "personal")
        provider.list_events.assert_called_once_with("2026-09-01", "2026-09-30", max_results=250)
        self.assertEqual(response["result"]["events"][0]["id"], "e1")

    def test_rejects_missing_start(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"end": "2026-09-30"}), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_only_go_may_call(self):
        response = request_handler.handle_request(
            envelope({"start": "a", "end": "b"}, caller="register"), "personal",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")


class TestCreateEvent(unittest.TestCase):
    def _input(self, **overrides):
        data = {"summary": "Meeting", "start": "2026-09-25T10:00:00Z", "end": "2026-09-25T11:00:00Z"}
        data.update(overrides)
        return data

    def test_creates_through_the_configured_provider(self):
        provider = MagicMock()
        provider.create_event.return_value = CreateEventResult(event=_event("e2"), duplicate=False)
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope(self._input(location="Room A", attendees=["a@example.com"]),
                         capability="calendar.create_event"),
                "personal",
            )
        self.assertFalse(response["result"]["duplicate"])
        self.assertEqual(response["result"]["event"]["id"], "e2")
        provider.create_event.assert_called_once_with(
            "Meeting", "2026-09-25T10:00:00Z", "2026-09-25T11:00:00Z",
            all_day=False, location="Room A", description="", attendees=["a@example.com"],
            recurrence=None, categories=[], resources=[])

    def test_reports_a_skipped_duplicate(self):
        provider = MagicMock()
        provider.create_event.return_value = CreateEventResult(event=_event("e1"), duplicate=True)
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope(self._input(), capability="calendar.create_event"), "personal",
            )
        self.assertTrue(response["result"]["duplicate"])

    def test_rejects_too_many_attendees(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(self._input(attendees=["a@example.com"] * 51), capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_missing_required_field_rejected(self):
        data = self._input()
        del data["end"]
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(data, capability="calendar.create_event"), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_passes_recurrence_and_categories_through(self):
        provider = MagicMock()
        provider.create_event.return_value = CreateEventResult(event=_event("e3"), duplicate=False)
        recurrence = {"freq": "WEEKLY", "by_day": ["MO"], "count": 10}
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope(self._input(recurrence=recurrence, categories=["Rehearsal"]),
                         capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["status"], "succeeded")
        provider.create_event.assert_called_once_with(
            "Meeting", "2026-09-25T10:00:00Z", "2026-09-25T11:00:00Z",
            all_day=False, location="", description="", attendees=[],
            recurrence=recurrence, categories=["Rehearsal"], resources=[])

    def test_passes_resources_through(self):
        provider = MagicMock()
        provider.create_event.return_value = CreateEventResult(event=_event("e4"), duplicate=False)
        resources = [{"resource_type": "Scoop", "code": "LHD-201"}]
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope(self._input(resources=resources), capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["status"], "succeeded")
        provider.create_event.assert_called_once_with(
            "Meeting", "2026-09-25T10:00:00Z", "2026-09-25T11:00:00Z",
            all_day=False, location="", description="", attendees=[],
            recurrence=None, categories=[], resources=resources)

    def test_rejects_resources_missing_required_keys(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(self._input(resources=[{"code": "LHD-201"}]), capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_rejects_recurrence_with_both_count_and_until(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(self._input(recurrence={"freq": "DAILY", "count": 5, "until": "2026-12-31"}),
                         capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_rejects_unknown_recurrence_freq(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(self._input(recurrence={"freq": "HOURLY"}), capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_rejects_too_many_categories(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope(self._input(categories=["x"] * 21), capability="calendar.create_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")


class TestUpdateEvent(unittest.TestCase):
    def test_updates_through_the_configured_provider(self):
        provider = MagicMock()
        provider.update_event.return_value = _event("e1")
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope({"event_id": "e1", "summary": "Updated"}, capability="calendar.update_event"),
                "personal",
            )
        self.assertEqual(response["result"]["event"]["id"], "e1")
        provider.update_event.assert_called_once_with("e1", summary="Updated")

    def test_only_given_fields_are_passed_through(self):
        provider = MagicMock()
        provider.update_event.return_value = _event("e1")
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            request_handler.handle_request(
                envelope({"event_id": "e1", "location": "Room B"}, capability="calendar.update_event"),
                "personal",
            )
        provider.update_event.assert_called_once_with("e1", location="Room B")

    def test_missing_event_id_rejected(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"summary": "Updated"}, capability="calendar.update_event"), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_no_fields_to_change_rejected(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"event_id": "e1"}, capability="calendar.update_event"), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_rejects_too_many_attendees(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"event_id": "e1", "attendees": ["a@example.com"] * 51},
                         capability="calendar.update_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_rejects_unknown_recurrence_freq(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"event_id": "e1", "recurrence": {"freq": "HOURLY"}},
                         capability="calendar.update_event"),
                "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_only_go_may_call(self):
        response = request_handler.handle_request(
            envelope({"event_id": "e1", "summary": "x"}, capability="calendar.update_event", caller="register"),
            "personal",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")


class TestDeleteEvent(unittest.TestCase):
    def test_deletes_through_the_configured_provider(self):
        provider = MagicMock()
        with patch.object(request_handler, "build_calendar_provider", return_value=provider):
            response = request_handler.handle_request(
                envelope({"event_id": "e1"}, capability="calendar.delete_event"), "personal",
            )
        self.assertEqual(response["result"], {"deleted": True})
        provider.delete_event.assert_called_once_with("e1")

    def test_missing_event_id_rejected(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({}, capability="calendar.delete_event"), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_extra_field_rejected(self):
        with patch.object(request_handler, "build_calendar_provider"):
            response = request_handler.handle_request(
                envelope({"event_id": "e1", "force": True}, capability="calendar.delete_event"), "personal",
            )
        self.assertEqual(response["error"]["code"], "OPERATION_REJECTED")

    def test_only_go_may_call(self):
        response = request_handler.handle_request(
            envelope({"event_id": "e1"}, capability="calendar.delete_event", caller="register"), "personal",
        )
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")


class TestEnvelope(unittest.TestCase):
    def test_unknown_capability_rejected(self):
        response = request_handler.handle_request(
            envelope({}, capability="calendar.not_a_real_capability"), "personal",
        )
        self.assertEqual(response["error"]["code"], "UNKNOWN_CAPABILITY")

    def test_missing_target_instance_rejected(self):
        response = request_handler.handle_request(
            envelope({"start": "a", "end": "b"}),
        )
        self.assertEqual(response["error"]["code"], "INVALID_TARGET")


if __name__ == "__main__":
    unittest.main()
