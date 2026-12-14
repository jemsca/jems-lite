import tempfile
import unittest
from pathlib import Path

from local_calendar_client import LocalCalendarClient


class TestLocalCalendarClient(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.client = LocalCalendarClient(self._tmpdir.name)

    def test_create_then_get_event(self):
        result = self.client.create_event(
            "Muck - LHD-201", "2026-11-04T07:00:00", "2026-11-04T09:00:00",
            location="Hdg 12",
        )
        self.assertFalse(result.duplicate)
        fetched = self.client.get_event(result.event.id)
        self.assertEqual(fetched.summary, "Muck - LHD-201")

    def test_create_event_dedups_same_time_and_location(self):
        first = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00", location="Hdg 12")
        second = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00", location="Hdg 12")
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.event.id, first.event.id)

    def test_list_events_filters_by_overlap_and_sorts(self):
        self.client.create_event("Late", "2026-11-04T09:00:00", "2026-11-04T10:00:00")
        self.client.create_event("Early", "2026-11-04T07:00:00", "2026-11-04T08:00:00")
        self.client.create_event("Outside window", "2026-11-05T07:00:00", "2026-11-05T08:00:00")
        events = self.client.list_events("2026-11-04T00:00:00", "2026-11-05T00:00:00")
        self.assertEqual([e.summary for e in events], ["Early", "Late"])

    def test_update_event_changes_only_given_fields(self):
        created = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00", location="Hdg 12")
        updated = self.client.update_event(created.event.id, summary="B")
        self.assertEqual(updated.summary, "B")
        self.assertEqual(updated.location, "Hdg 12")

    def test_delete_event_removes_it(self):
        created = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00")
        self.client.delete_event(created.event.id)
        with self.assertRaises(LookupError):
            self.client.get_event(created.event.id)

    def test_get_event_missing_raises(self):
        with self.assertRaises(LookupError):
            self.client.get_event("nope")

    def test_resources_round_trip(self):
        resources = [{"resource_type": "Scoop", "code": "LHD-201"}]
        created = self.client.create_event(
            "Muck", "2026-11-04T07:00:00", "2026-11-04T09:00:00", resources=resources,
        )
        self.assertEqual(created.event.resources, resources)
        fetched = self.client.get_event(created.event.id)
        self.assertEqual(fetched.resources, resources)

    def test_no_resources_defaults_empty(self):
        created = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00")
        self.assertEqual(created.event.resources, [])

    def test_update_event_can_change_resources(self):
        created = self.client.create_event("A", "2026-11-04T07:00:00", "2026-11-04T09:00:00")
        resources = [{"resource_type": "Scoop", "code": "LHD-201"}]
        updated = self.client.update_event(created.event.id, resources=resources)
        self.assertEqual(updated.resources, resources)


if __name__ == "__main__":
    unittest.main()
