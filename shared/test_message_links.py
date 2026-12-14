import unittest
from urllib.parse import parse_qs, urlsplit

from shared.message_links import (
    add_message_reference, message_references, referenced_conversation_ids,
    referenced_message_ids,
)


class TestMessageLinks(unittest.TestCase):
    def test_adds_references_without_changing_provider_route(self):
        url = "https://mail.example/view?folder=INBOX#message-1"
        linked = add_message_reference(
            url, "INBOX::1", "thread-1", "2026-10-08T12:00:00+00:00",
        )
        parts = urlsplit(linked)
        self.assertEqual(parts.path, "/view")
        self.assertEqual(parts.fragment, "message-1")
        query = parse_qs(parts.query)
        self.assertEqual(query["folder"], ["INBOX"])
        self.assertEqual(query["jems_message_id"], ["INBOX::1"])
        self.assertEqual(query["jems_conversation_id"], ["thread-1"])
        self.assertEqual(query["jems_tagged_at"], ["2026-10-08T12:00:00+00:00"])

    def test_extracts_references_from_multiple_subject_links(self):
        note = (
            "[First](https://mail.example/a?jems_message_id=m1&jems_conversation_id=c1) "
            "[Second](https://mail.example/b?jems_message_id=m2&jems_conversation_id=c2)"
        )
        self.assertEqual(referenced_message_ids(note), {"m1", "m2"})
        self.assertEqual(referenced_conversation_ids(note), {"c1", "c2"})
        self.assertEqual(
            message_references(note),
            [("m1", "c1", None), ("m2", "c2", None)],
        )

    def test_replaces_metadata_values_instead_of_duplicating_them(self):
        first = add_message_reference("https://mail.example/message", "m1", "c1")
        second = add_message_reference(first, "m1", "c2")
        self.assertEqual(referenced_conversation_ids(f"[Subject]({second})"), {"c2"})


if __name__ == "__main__":
    unittest.main()
