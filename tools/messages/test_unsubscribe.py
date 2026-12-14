"""Offline tests for unsubscribe.py's pure List-Unsubscribe parsing."""

import unittest

from unsubscribe import find_unsubscribe_link, parse_list_unsubscribe


class TestParseListUnsubscribe(unittest.TestCase):
    def test_parses_both_mailto_and_url(self):
        info = parse_list_unsubscribe("<mailto:unsub@example.com>, <https://example.com/u?id=1>")
        self.assertEqual(info["mailto"], "mailto:unsub@example.com")
        self.assertEqual(info["url"], "https://example.com/u?id=1")
        self.assertFalse(info["one_click"])

    def test_parses_url_only(self):
        info = parse_list_unsubscribe("<https://example.com/u?id=1>")
        self.assertIsNone(info["mailto"])
        self.assertEqual(info["url"], "https://example.com/u?id=1")

    def test_parses_mailto_only(self):
        info = parse_list_unsubscribe("<mailto:unsub@example.com>")
        self.assertEqual(info["mailto"], "mailto:unsub@example.com")
        self.assertIsNone(info["url"])

    def test_missing_header_returns_all_empty(self):
        info = parse_list_unsubscribe(None)
        self.assertEqual(info, {"mailto": None, "url": None, "one_click": False})

    def test_empty_string_header_returns_all_empty(self):
        info = parse_list_unsubscribe("")
        self.assertEqual(info, {"mailto": None, "url": None, "one_click": False})

    def test_one_click_true_only_with_url_and_matching_post_header(self):
        info = parse_list_unsubscribe(
            "<https://example.com/u?id=1>", "List-Unsubscribe=One-Click",
        )
        self.assertTrue(info["one_click"])

    def test_one_click_false_without_post_header(self):
        info = parse_list_unsubscribe("<https://example.com/u?id=1>")
        self.assertFalse(info["one_click"])

    def test_one_click_false_without_a_url_even_with_post_header(self):
        info = parse_list_unsubscribe("<mailto:unsub@example.com>", "List-Unsubscribe=One-Click")
        self.assertFalse(info["one_click"])

    def test_one_click_is_case_insensitive(self):
        info = parse_list_unsubscribe(
            "<https://example.com/u?id=1>", "list-unsubscribe=one-click",
        )
        self.assertTrue(info["one_click"])

    def test_first_of_each_kind_wins_when_duplicated(self):
        info = parse_list_unsubscribe(
            "<mailto:first@example.com>, <mailto:second@example.com>, "
            "<https://example.com/first>, <https://example.com/second>",
        )
        self.assertEqual(info["mailto"], "mailto:first@example.com")
        self.assertEqual(info["url"], "https://example.com/first")


class TestFindUnsubscribeLink(unittest.TestCase):
    def test_finds_html_anchor_with_unsubscribe_text(self):
        body = '<p><a href="https://example.com/preferences?id=1">Unsubscribe</a></p>'
        self.assertEqual(find_unsubscribe_link(body), "https://example.com/preferences?id=1")

    def test_finds_google_groups_style_mailto_next_to_unsubscribe_language(self):
        body = "To unsubscribe from this group, send an email to mailto:group+unsubscribe@lists.test"
        self.assertEqual(
            find_unsubscribe_link(body), "mailto:group+unsubscribe@lists.test",
        )

    def test_finds_plain_url_when_unsubscribe_term_is_nearby(self):
        body = "To stop receiving these messages, visit https://example.com/manage?id=1"
        self.assertEqual(find_unsubscribe_link(body), "https://example.com/manage?id=1")

    def test_does_not_choose_unrelated_url_without_unsubscribe_context(self):
        self.assertIsNone(find_unsubscribe_link("Visit https://example.com/booking"))

    def test_does_not_treat_unsubscribe_copy_without_link_as_a_target(self):
        self.assertIsNone(find_unsubscribe_link("You can unsubscribe at any time."))


if __name__ == "__main__":
    unittest.main()
