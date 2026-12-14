import unittest

from routing import DEFAULT_ROUTING_PROFILE, validate_routing_profile, warn_unwired_destinations


class TestValidateRoutingProfile(unittest.TestCase):
    def test_default_profile_is_valid(self):
        validate_routing_profile(DEFAULT_ROUTING_PROFILE)  # no raise

    def test_known_destinations_are_valid(self):
        validate_routing_profile({"rules": [
            {"classifier": "acknowledge", "destination": "filed"},
            {"destination": "events"},
            {"destination": "memories"},
            {"destination": "tasks"},
            {"destination": "photos"},
            {"destination": "files"},
        ]})  # no raise

    def test_unknown_destination_raises(self):
        with self.assertRaises(ValueError):
            validate_routing_profile({"rules": [{"destination": "spam_folder"}]})


class TestWarnUnwiredDestinations(unittest.TestCase):
    def test_prints_for_unwired_destination(self):
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            warn_unwired_destinations([{"classifier": "x", "destination": "memories"}])
        self.assertIn("not yet wired", buf.getvalue())

    def test_silent_for_wired_destination(self):
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            warn_unwired_destinations([{"classifier": "acknowledge", "destination": "filed"}])
            warn_unwired_destinations([{"classifier": "x", "destination": "events"}])
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
