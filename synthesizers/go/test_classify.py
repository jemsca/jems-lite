import unittest

from classify import classify_acknowledge


class TestClassifyAcknowledge(unittest.TestCase):
    def test_matches_short_thank_you(self):
        self.assertTrue(classify_acknowledge("Re: invoice", "Thanks so much!"))

    def test_matches_got_it(self):
        self.assertTrue(classify_acknowledge("Re: schedule", "Got it, will do."))

    def test_rejects_question(self):
        self.assertFalse(classify_acknowledge("Re: invoice", "Thanks - can you also send the receipt?"))

    def test_rejects_long_message(self):
        long_text = "Thanks! " + ("more text " * 40)
        self.assertFalse(classify_acknowledge("Re: invoice", long_text))

    def test_rejects_unrelated_content(self):
        self.assertFalse(classify_acknowledge("New request", "Can you look into the header bug?"))

    def test_empty_text(self):
        self.assertFalse(classify_acknowledge("", ""))


if __name__ == "__main__":
    unittest.main()
