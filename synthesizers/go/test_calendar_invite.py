import unittest

from calendar_invite import parse_event

_BASIC_ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
SUMMARY:Team Meeting
DTSTART:20261001T100000Z
DTEND:20261001T110000Z
LOCATION:Room A
DESCRIPTION:Discuss roadmap
END:VEVENT
END:VCALENDAR
"""

_ALL_DAY_ICS = b"""BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Holiday
DTSTART;VALUE=DATE:20261225
DTEND;VALUE=DATE:20261226
END:VEVENT
END:VCALENDAR
"""

_FOLDED_ICS = b"""BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:A very long meeting title that got
  folded across two lines
DTSTART:20261001T100000Z
DTEND:20261001T110000Z
END:VEVENT
END:VCALENDAR
"""

_NO_EVENT_ICS = b"""BEGIN:VCALENDAR
BEGIN:VTIMEZONE
TZID:America/Toronto
END:VTIMEZONE
END:VCALENDAR
"""

_MULTI_EVENT_ICS = b"""BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:First
DTSTART:20261001T100000Z
DTEND:20261001T110000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Second
DTSTART:20261002T100000Z
DTEND:20261002T110000Z
END:VEVENT
END:VCALENDAR
"""


class TestParseEvent(unittest.TestCase):
    def test_parses_summary_start_end_location_description(self):
        event = parse_event(_BASIC_ICS)
        self.assertEqual(event["summary"], "Team Meeting")
        self.assertEqual(event["start"], "2026-10-01T10:00:00Z")
        self.assertEqual(event["end"], "2026-10-01T11:00:00Z")
        self.assertEqual(event["location"], "Room A")
        self.assertEqual(event["description"], "Discuss roadmap")
        self.assertFalse(event["all_day"])

    def test_all_day_event_uses_bare_dates(self):
        event = parse_event(_ALL_DAY_ICS)
        self.assertTrue(event["all_day"])
        self.assertEqual(event["start"], "2026-12-25")
        self.assertEqual(event["end"], "2026-12-26")

    def test_unfolds_continuation_lines(self):
        event = parse_event(_FOLDED_ICS)
        self.assertEqual(event["summary"], "A very long meeting title that got folded across two lines")

    def test_no_vevent_returns_none(self):
        self.assertIsNone(parse_event(_NO_EVENT_ICS))

    def test_only_the_first_vevent_is_returned(self):
        event = parse_event(_MULTI_EVENT_ICS)
        self.assertEqual(event["summary"], "First")

    def test_missing_dtend_falls_back_to_dtstart(self):
        ics = b"BEGIN:VEVENT\nSUMMARY:x\nDTSTART:20261001T100000Z\nEND:VEVENT\n"
        event = parse_event(ics)
        self.assertEqual(event["end"], event["start"])

    def test_missing_dtstart_returns_none(self):
        ics = b"BEGIN:VEVENT\nSUMMARY:x\nEND:VEVENT\n"
        self.assertIsNone(parse_event(ics))

    def test_not_valid_text_returns_none(self):
        self.assertIsNone(parse_event(b"\xff\xfe\x00\x01"))


if __name__ == "__main__":
    unittest.main()
