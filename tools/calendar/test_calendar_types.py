"""Offline tests for calendar_types.py's own neutral recurrence
translation - pure functions, no provider API involved."""

import unittest

from calendar_types import (
    embed_resources, extract_resources,
    recurrence_from_google, recurrence_from_graph, recurrence_to_google, recurrence_to_graph,
)


class TestRecurrenceToGoogle(unittest.TestCase):
    def test_simple_weekly_rrule(self):
        self.assertEqual(
            recurrence_to_google({"freq": "WEEKLY", "by_day": ["MO"], "count": 10}),
            ["RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=10"],
        )

    def test_interval_and_until(self):
        self.assertEqual(
            recurrence_to_google({"freq": "DAILY", "interval": 2, "until": "2026-12-31"}),
            ["RRULE:FREQ=DAILY;INTERVAL=2;UNTIL=20261231"],
        )

    def test_default_interval_is_omitted(self):
        self.assertEqual(recurrence_to_google({"freq": "MONTHLY"}), ["RRULE:FREQ=MONTHLY"])


class TestRecurrenceFromGoogle(unittest.TestCase):
    def test_parses_weekly_rrule(self):
        self.assertEqual(
            recurrence_from_google(["RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=10"]),
            {"freq": "WEEKLY", "interval": 2, "by_day": ["MO", "WE"], "count": 10},
        )

    def test_none_when_no_recurrence(self):
        self.assertIsNone(recurrence_from_google(None))
        self.assertIsNone(recurrence_from_google([]))

    def test_ignores_exdate_only_lists(self):
        self.assertIsNone(recurrence_from_google(["EXDATE:20261005T190000Z"]))

    def test_round_trips_through_to_google(self):
        original = {"freq": "WEEKLY", "interval": 2, "by_day": ["MO", "WE"], "count": 10}
        self.assertEqual(recurrence_from_google(recurrence_to_google(original)), original)


class TestRecurrenceToGraph(unittest.TestCase):
    def test_weekly_defaults_days_of_week_to_starts_own_weekday(self):
        result = recurrence_to_graph({"freq": "WEEKLY", "count": 5}, "2026-10-05T19:00:00Z")  # a Monday
        self.assertEqual(result["pattern"], {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]})
        self.assertEqual(result["range"], {"type": "numbered", "startDate": "2026-10-05", "numberOfOccurrences": 5})

    def test_weekly_with_explicit_by_day(self):
        result = recurrence_to_graph(
            {"freq": "WEEKLY", "by_day": ["MO", "WE"], "until": "2026-12-31"}, "2026-10-05T19:00:00Z")
        self.assertEqual(result["pattern"]["daysOfWeek"], ["monday", "wednesday"])
        self.assertEqual(result["range"], {"type": "endDate", "startDate": "2026-10-05", "endDate": "2026-12-31"})

    def test_monthly_derives_day_of_month_from_start(self):
        result = recurrence_to_graph({"freq": "MONTHLY"}, "2026-10-05T19:00:00Z")
        self.assertEqual(result["pattern"], {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 5})
        self.assertEqual(result["range"], {"type": "noEnd", "startDate": "2026-10-05"})

    def test_yearly_derives_day_and_month_from_start(self):
        result = recurrence_to_graph({"freq": "YEARLY"}, "2026-10-05T19:00:00Z")
        self.assertEqual(result["pattern"], {"type": "absoluteYearly", "interval": 1, "dayOfMonth": 5, "month": 10})

    def test_daily_has_no_extra_pattern_fields(self):
        result = recurrence_to_graph({"freq": "DAILY", "interval": 3}, "2026-10-05T19:00:00Z")
        self.assertEqual(result["pattern"], {"type": "daily", "interval": 3})


class TestRecurrenceFromGraph(unittest.TestCase):
    def test_none_when_no_recurrence(self):
        self.assertIsNone(recurrence_from_graph(None))

    def test_parses_weekly_numbered(self):
        raw = {
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday", "wednesday"]},
            "range": {"type": "numbered", "startDate": "2026-10-05", "numberOfOccurrences": 10},
        }
        self.assertEqual(
            recurrence_from_graph(raw),
            {"freq": "WEEKLY", "interval": 1, "by_day": ["MO", "WE"], "count": 10},
        )

    def test_parses_end_date_range(self):
        raw = {
            "pattern": {"type": "daily", "interval": 1},
            "range": {"type": "endDate", "startDate": "2026-10-05", "endDate": "2026-12-31"},
        }
        self.assertEqual(recurrence_from_graph(raw), {"freq": "DAILY", "interval": 1, "until": "2026-12-31"})

    def test_round_trips_through_to_graph(self):
        original = {"freq": "WEEKLY", "interval": 2, "by_day": ["MO", "WE"], "count": 10}
        self.assertEqual(
            recurrence_from_graph(recurrence_to_graph(original, "2026-10-05T19:00:00Z")), original)


class TestEmbedExtractResources(unittest.TestCase):
    def test_no_resources_returns_bare_description(self):
        self.assertEqual(embed_resources("some notes", []), "some notes")

    def test_round_trips(self):
        resources = [{"resource_type": "Scoop", "code": "LHD-201"}]
        embedded = embed_resources("some notes", resources)
        parsed, description = extract_resources(embedded)
        self.assertEqual(parsed, resources)
        self.assertEqual(description, "some notes")

    def test_no_marker_returns_empty_resources_and_original_description(self):
        parsed, description = extract_resources("just plain text")
        self.assertEqual(parsed, [])
        self.assertEqual(description, "just plain text")

    def test_malformed_json_after_marker_is_never_raised(self):
        parsed, description = extract_resources("notes\n---jems:resources---\nnot json")
        self.assertEqual(parsed, [])
        self.assertEqual(description, "notes\n---jems:resources---\nnot json")

    def test_re_embedding_is_idempotent(self):
        first = embed_resources("notes", [{"resource_type": "Scoop", "code": "LHD-201"}])
        second = embed_resources(first, [{"resource_type": "Scoop", "code": "LHD-796"}])
        parsed, description = extract_resources(second)
        self.assertEqual(parsed, [{"resource_type": "Scoop", "code": "LHD-796"}])
        self.assertEqual(description, "notes")

    def test_empty_description_and_no_resources(self):
        self.assertEqual(embed_resources("", []), "")
        self.assertEqual(extract_resources(""), ([], ""))


if __name__ == "__main__":
    unittest.main()
