import unittest

import template_conditions as tc


class TestTokenizeNaturalList(unittest.TestCase):
    def test_splits_on_or_and_strips_only(self):
        self.assertEqual(tc.tokenize_natural_list("PayPal or Credit Card only"), ["paypal", "credit card"])

    def test_splits_on_commas(self):
        self.assertEqual(tc.tokenize_natural_list("Cheque, E-Transfer"), ["cheque", "e-transfer"])

    def test_splits_on_semicolons_and_and(self):
        self.assertEqual(tc.tokenize_natural_list("A; B and C"), ["a", "b", "c"])

    def test_case_insensitive(self):
        self.assertEqual(tc.tokenize_natural_list("PAYPAL OR CREDIT CARD"), ["paypal", "credit card"])

    def test_empty_string(self):
        self.assertEqual(tc.tokenize_natural_list(""), [])

    def test_none_is_empty(self):
        self.assertEqual(tc.tokenize_natural_list(None), [])


class TestParseInlineQualifier(unittest.TestCase):
    def test_extracts_base_title_and_tokens(self):
        base, tokens = tc.parse_inline_qualifier("Add approval PDF to payment [PayPal or Credit Card only]")
        self.assertEqual(base, "Add approval PDF to payment")
        self.assertEqual(tokens, ["paypal", "credit card"])

    def test_no_bracket_returns_none_tokens(self):
        base, tokens = tc.parse_inline_qualifier("Reconcile payments")
        self.assertEqual(base, "Reconcile payments")
        self.assertIsNone(tokens)

    def test_empty_content(self):
        base, tokens = tc.parse_inline_qualifier("")
        self.assertEqual(base, "")
        self.assertIsNone(tokens)

    def test_whole_bracket_content_is_not_confused_with_inline(self):
        """"[Payment Method]" alone has no base title in front of the
        bracket - parse_inline_qualifier still parses it structurally
        (empty base), but parse_branch_field is the one that actually
        recognizes this shape as a branch marker, not this function."""
        base, tokens = tc.parse_inline_qualifier("[Payment Method]")
        self.assertEqual(base, "")
        self.assertEqual(tokens, ["payment method"])


class TestParseBranchField(unittest.TestCase):
    def test_whole_bracket_content_is_a_branch_marker(self):
        self.assertEqual(tc.parse_branch_field("[Payment Method]"), "payment method")

    def test_leading_or_trailing_whitespace_ignored(self):
        self.assertEqual(tc.parse_branch_field("  [Payment Method]  "), "payment method")

    def test_step_with_trailing_qualifier_is_not_a_branch_marker(self):
        self.assertIsNone(tc.parse_branch_field("Add approval PDF to payment [PayPal or Credit Card only]"))

    def test_plain_step_title_is_not_a_branch_marker(self):
        self.assertIsNone(tc.parse_branch_field("Respond to request"))


class TestIsFallbackCase(unittest.TestCase):
    def test_other_matches_case_insensitively(self):
        self.assertTrue(tc.is_fallback_case("Other"))
        self.assertTrue(tc.is_fallback_case("OTHER"))
        self.assertTrue(tc.is_fallback_case("  other  "))

    def test_non_other_does_not_match(self):
        self.assertFalse(tc.is_fallback_case("PayPal, Credit Card"))


class TestCaseMatches(unittest.TestCase):
    def test_matches_one_of_several_labels(self):
        self.assertTrue(tc.case_matches("PayPal, Credit Card", "PayPal"))
        self.assertTrue(tc.case_matches("PayPal, Credit Card", "Credit Card"))

    def test_case_insensitive(self):
        self.assertTrue(tc.case_matches("paypal, credit card", "PAYPAL"))

    def test_no_match(self):
        self.assertFalse(tc.case_matches("PayPal, Credit Card", "Cheque"))


class TestQualifierMatches(unittest.TestCase):
    def test_none_tokens_is_always_unconditional_true(self):
        self.assertTrue(tc.qualifier_matches(None, []))
        self.assertTrue(tc.qualifier_matches(None, ["PayPal"]))

    def test_matches_when_a_known_value_is_among_tokens(self):
        self.assertTrue(tc.qualifier_matches(["paypal", "credit card"], ["PayPal"]))

    def test_no_match_when_no_known_value_present(self):
        self.assertFalse(tc.qualifier_matches(["paypal", "credit card"], ["Cheque"]))

    def test_empty_known_values_never_matches_a_real_qualifier(self):
        self.assertFalse(tc.qualifier_matches(["paypal"], []))


if __name__ == "__main__":
    unittest.main()
