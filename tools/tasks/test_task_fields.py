"""Offline tests for task_fields.py."""

import unittest

import task_fields


class TestComposeTaskLine(unittest.TestCase):
    def test_title_only(self):
        self.assertEqual(task_fields.compose_task_line("Write the engine"), "Write the engine")

    def test_title_and_priority(self):
        self.assertEqual(
            task_fields.compose_task_line("Write the engine", priority="high"),
            "Write the engine ⏫",
        )

    def test_unknown_priority_raises(self):
        with self.assertRaises(ValueError):
            task_fields.compose_task_line("x", priority="urgent")


class TestParseTaskLine(unittest.TestCase):
    def test_title_only(self):
        self.assertEqual(task_fields.parse_task_line("Write the engine"), ("Write the engine", None))

    def test_round_trips_with_compose(self):
        composed = task_fields.compose_task_line("Write the engine", priority="low")
        self.assertEqual(task_fields.parse_task_line(composed), ("Write the engine", "low"))

    def test_priority_only(self):
        title, priority = task_fields.parse_task_line("Task \U0001F53D")
        self.assertEqual(title, "Task")
        self.assertEqual(priority, "low")


class TestComposeTaskId(unittest.TestCase):
    def test_no_id_leaves_title_unchanged(self):
        self.assertEqual(task_fields.compose_task_id("Write the engine"), "Write the engine")

    def test_id_prefixes_the_title(self):
        self.assertEqual(task_fields.compose_task_id("Write the engine", 42), "#42 Write the engine")

    def test_composes_with_priority_id_first(self):
        with_id = task_fields.compose_task_id("Write the engine", 42)
        self.assertEqual(task_fields.compose_task_line(with_id, priority="high"), "#42 Write the engine ⏫")


class TestParseTaskId(unittest.TestCase):
    def test_no_id(self):
        self.assertEqual(task_fields.parse_task_id("Write the engine"), (None, "Write the engine"))

    def test_round_trips_with_compose(self):
        composed = task_fields.compose_task_id("Write the engine", 42)
        self.assertEqual(task_fields.parse_task_id(composed), (42, "Write the engine"))

    def test_round_trips_through_both_id_and_priority(self):
        composed = task_fields.compose_task_line(task_fields.compose_task_id("Write the engine", 42), priority="low")
        task_id, rest = task_fields.parse_task_id(composed)
        title, priority = task_fields.parse_task_line(rest)
        self.assertEqual((task_id, title, priority), (42, "Write the engine", "low"))


class TestNextTaskId(unittest.TestCase):
    def test_empty_starts_at_one(self):
        self.assertEqual(task_fields.next_task_id([]), 1)

    def test_picks_one_past_the_max(self):
        self.assertEqual(task_fields.next_task_id([1, 5, 3]), 6)

    def test_gaps_are_not_reused(self):
        self.assertEqual(task_fields.next_task_id([1, 2, 3, 17, 20, 22]), 23)


class TestComposeNoteWithDue(unittest.TestCase):
    def test_no_due_no_note(self):
        self.assertEqual(task_fields.compose_note_with_due(None), "")

    def test_no_due_keeps_note_untouched(self):
        self.assertEqual(task_fields.compose_note_with_due(None, "some note"), "some note")

    def test_due_only(self):
        self.assertEqual(
            task_fields.compose_note_with_due("2026-09-17"), "\U0001F4C5 2026-09-17"
        )

    def test_due_and_note(self):
        self.assertEqual(
            task_fields.compose_note_with_due("2026-09-17", "some note"),
            "\U0001F4C5 2026-09-17\n\nsome note",
        )

    def test_bad_due_date_raises(self):
        with self.assertRaises(ValueError):
            task_fields.compose_note_with_due("not-a-date")

    def test_empty_due_string_clears_it(self):
        self.assertEqual(task_fields.compose_note_with_due("", "some note"), "some note")


class TestSplitDueFromNote(unittest.TestCase):
    def test_empty_note(self):
        self.assertEqual(task_fields.split_due_from_note(""), (None, ""))

    def test_no_due_line(self):
        self.assertEqual(
            task_fields.split_due_from_note("just a note"), (None, "just a note")
        )

    def test_due_only(self):
        self.assertEqual(
            task_fields.split_due_from_note("\U0001F4C5 2026-09-17"), ("2026-09-17", "")
        )

    def test_round_trips_with_compose(self):
        composed = task_fields.compose_note_with_due("2026-09-17", "some note")
        self.assertEqual(task_fields.split_due_from_note(composed), ("2026-09-17", "some note"))

    def test_multi_paragraph_rest_preserved(self):
        composed = task_fields.compose_note_with_due("2026-09-17", "para one\n\npara two")
        self.assertEqual(
            task_fields.split_due_from_note(composed), ("2026-09-17", "para one\n\npara two")
        )


class TestComposeNoteWithFields(unittest.TestCase):
    def test_no_fields_leaves_note_untouched(self):
        self.assertEqual(task_fields.compose_note_with_fields("plain note"), "plain note")

    def test_matches_compose_note_with_due_when_only_due_given(self):
        self.assertEqual(
            task_fields.compose_note_with_fields("some note", due="2026-09-17"),
            task_fields.compose_note_with_due("2026-09-17", "some note"),
        )

    def test_every_field_together(self):
        note = task_fields.compose_note_with_fields(
            "Free text.", due="2026-11-05", start="2026-11-05T07:00:00",
            end="2026-11-05T15:00:00", custom_fields={"crew": "A", "bucket_count": 12},
            attachments=["files/hazard1.jpg"],
        )
        self.assertEqual(note, (
            "\U0001F4C5 2026-11-05\n\n"
            "\U0001F550 start: 2026-11-05T07:00:00\n\n"
            "\U0001F3C1 end: 2026-11-05T15:00:00\n\n"
            "\U0001F3F7 bucket_count: 12\n\n"
            "\U0001F3F7 crew: A\n\n"
            "\U0001F4CE files/hazard1.jpg\n\n"
            "Free text."
        ))

    def test_headers_only_no_trailing_note(self):
        note = task_fields.compose_note_with_fields(start="2026-11-05T07:00:00")
        self.assertEqual(note, "\U0001F550 start: 2026-11-05T07:00:00")

    def test_multiple_attachments_keep_given_order(self):
        note = task_fields.compose_note_with_fields(attachments=["a.jpg", "b.jpg"])
        self.assertEqual(note, "\U0001F4CE a.jpg\n\n\U0001F4CE b.jpg")


class TestSplitStructuredFields(unittest.TestCase):
    def test_empty_note(self):
        self.assertEqual(task_fields.split_structured_fields(""), (None, None, None, {}, [], ""))

    def test_round_trips_with_compose(self):
        composed = task_fields.compose_note_with_fields(
            "Free text.", due="2026-11-05", start="2026-11-05T07:00:00",
            end="2026-11-05T15:00:00", custom_fields={"crew": "A", "bucket_count": 12},
            attachments=["files/hazard1.jpg"],
        )
        self.assertEqual(
            task_fields.split_structured_fields(composed),
            ("2026-11-05", "2026-11-05T07:00:00", "2026-11-05T15:00:00",
             {"crew": "A", "bucket_count": "12"}, ["files/hazard1.jpg"], "Free text."),
        )

    def test_order_independent_at_write_time_still_parses(self):
        # compose() always writes due/start/end/custom/attachment in that
        # order, but split() must not assume any particular order survives
        # (e.g. a note hand-edited in Dynalist/Obsidian).
        note = "\U0001F4CE a.jpg\n\n\U0001F550 start: 2026-11-05T07:00:00\n\nFree text."
        self.assertEqual(
            task_fields.split_structured_fields(note),
            (None, "2026-11-05T07:00:00", None, {}, ["a.jpg"], "Free text."),
        )

    def test_colon_led_free_text_is_not_mistaken_for_a_custom_field(self):
        # A legitimate note paragraph can itself look like "key: value"
        # (e.g. "Re: the water pump") - only the dedicated marker emoji
        # distinguishes a real custom field from this.
        note = "Re: the water pump\n\nsecond para"
        self.assertEqual(task_fields.split_structured_fields(note), (None, None, None, {}, [], note))

    def test_no_markers_at_all_returns_note_unchanged(self):
        self.assertEqual(
            task_fields.split_structured_fields("just a plain note"),
            (None, None, None, {}, [], "just a plain note"),
        )


if __name__ == "__main__":
    unittest.main()
