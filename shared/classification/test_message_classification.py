import unittest

from shared.classification.message_classification import classify_acknowledge, strip_quoted


class TestClassifyAcknowledge(unittest.TestCase):
    def test_matches_short_thank_you(self):
        self.assertTrue(classify_acknowledge("Re: invoice", "Thanks so much!"))

    def test_matches_got_it(self):
        self.assertTrue(classify_acknowledge("Re: schedule", "Got it, will do."))

    def test_matches_thumbs_up_reaction(self):
        self.assertTrue(classify_acknowledge("Re: schedule", "👍"))

    def test_thumbs_up_does_not_override_question_guard(self):
        self.assertFalse(classify_acknowledge("Re: schedule", "👍 Can you confirm?"))

    def test_rejects_question(self):
        self.assertFalse(
            classify_acknowledge("Re: invoice", "Thanks - can you also send the receipt?")
        )

    def test_rejects_long_message(self):
        long_text = "Thanks! " + ("more text " * 40)
        self.assertFalse(classify_acknowledge("Re: invoice", long_text))

    def test_rejects_unrelated_content(self):
        self.assertFalse(
            classify_acknowledge("New request", "Can you look into the header bug?")
        )

    def test_empty_text(self):
        self.assertFalse(classify_acknowledge("", ""))

    def test_matches_a_short_acknowledgement_after_a_quoted_approval(self):
        """Regression for the real false negative: a short acknowledgement quoting a prior approval message wasn't recognized because the quoted history alone was long enough to trip the length guard when passed in unstripped."""
        body = (
            "Thanks!\n\n"
            "On Wed, Oct 1, 2026 at 9:00 AM Taylor Reed <taylor@example.com> wrote:\n"
            "> Approved - go ahead and process it. Let me know if you need "
            "anything else from me on this one?"
        )
        self.assertTrue(classify_acknowledge("Re: Refund approval", strip_quoted(body)))
        self.assertFalse(classify_acknowledge("Re: Refund approval", body))


class TestStripQuoted(unittest.TestCase):
    def test_drops_an_on_wrote_quote_block(self):
        body = "I need to withdraw.\n\nOn Mon, Jan 1, 2026 at 1:00 PM X wrote:\n> details"
        self.assertEqual(strip_quoted(body), "I need to withdraw.")

    def test_drops_a_forwarded_message_block(self):
        body = "See below\n---------- Forwarded message ---------\nFrom: someone"
        self.assertEqual(strip_quoted(body), "See below")

    def test_returns_the_whole_body_when_nothing_is_quoted(self):
        self.assertEqual(strip_quoted("Just a note, nothing quoted."), "Just a note, nothing quoted.")

    def test_handles_none(self):
        self.assertEqual(strip_quoted(None), "")


if __name__ == "__main__":
    unittest.main()
