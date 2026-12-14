import unittest
from unittest.mock import MagicMock, patch

import requests
import requests.structures

from http_retry import call_with_retry, with_default_timeout, DEFAULT_TIMEOUT, MAX_RETRY_AFTER


def _resp(status=200):
    r = MagicMock()
    r.status_code = status
    return r


class TestCallWithRetry(unittest.TestCase):
    def test_succeeds_first_try_no_sleep(self):
        make_request = MagicMock(return_value=_resp(200))
        with patch("http_retry.time.sleep") as mock_sleep:
            resp = call_with_retry(make_request)
        self.assertEqual(resp.status_code, 200)
        mock_sleep.assert_not_called()
        self.assertEqual(make_request.call_count, 1)

    def test_retries_connection_error_then_succeeds(self):
        make_request = MagicMock(side_effect=[
            requests.exceptions.ConnectionError("reset"),
            _resp(200),
        ])
        with patch("http_retry.time.sleep") as mock_sleep:
            resp = call_with_retry(make_request)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(make_request.call_count, 2)
        mock_sleep.assert_called_once_with(2)   # 2 * 2**0

    def test_backoff_doubles_each_attempt(self):
        make_request = MagicMock(side_effect=[
            requests.exceptions.ConnectionError("reset"),
            requests.exceptions.ConnectionError("reset"),
            requests.exceptions.ConnectionError("reset"),
            _resp(200),
        ])
        with patch("http_retry.time.sleep") as mock_sleep:
            call_with_retry(make_request)
        mock_sleep.assert_any_call(2)    # attempt 0: 2 * 2**0
        mock_sleep.assert_any_call(4)    # attempt 1: 2 * 2**1
        mock_sleep.assert_any_call(8)    # attempt 2: 2 * 2**2

    def test_raises_runtime_error_after_exhausting_attempts(self):
        make_request = MagicMock(side_effect=requests.exceptions.ConnectionError("reset"))
        with patch("http_retry.time.sleep"):
            with self.assertRaises(RuntimeError):
                call_with_retry(make_request, attempts=3)
        self.assertEqual(make_request.call_count, 3)

    def test_retries_retryable_status_then_succeeds(self):
        make_request = MagicMock(side_effect=[_resp(503), _resp(200)])
        with patch("http_retry.time.sleep"):
            resp = call_with_retry(make_request)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(make_request.call_count, 2)

    def test_non_retryable_status_returned_immediately_no_retry(self):
        make_request = MagicMock(return_value=_resp(404))
        with patch("http_retry.time.sleep") as mock_sleep:
            resp = call_with_retry(make_request)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(make_request.call_count, 1)
        mock_sleep.assert_not_called()

    def test_last_attempt_returns_response_even_if_still_retryable_status(self):
        make_request = MagicMock(return_value=_resp(503))
        with patch("http_retry.time.sleep"):
            resp = call_with_retry(make_request, attempts=2)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(make_request.call_count, 2)

    def test_custom_retryable_statuses(self):
        make_request = MagicMock(side_effect=[_resp(418), _resp(200)])
        with patch("http_retry.time.sleep"):
            resp = call_with_retry(make_request, retryable_statuses=(418,))
        self.assertEqual(resp.status_code, 200)


class TestRetryAfter(unittest.TestCase):
    def _throttled(self, retry_after):
        r = _resp(429)
        r.headers = requests.structures.CaseInsensitiveDict({"Retry-After": retry_after})
        return r

    def test_429_waits_for_retry_after_seconds(self):
        make_request = MagicMock(side_effect=[self._throttled("7"), _resp(200)])
        with patch("http_retry.time.sleep") as mock_sleep:
            resp = call_with_retry(make_request)
        self.assertEqual(resp.status_code, 200)
        mock_sleep.assert_called_once_with(7.0)

    def test_retry_after_header_name_is_case_insensitive(self):
        r = _resp(429)
        r.headers = requests.structures.CaseInsensitiveDict({"retry-after": "3"})
        make_request = MagicMock(side_effect=[r, _resp(200)])
        with patch("http_retry.time.sleep") as mock_sleep:
            call_with_retry(make_request)
        mock_sleep.assert_called_once_with(3.0)

    def test_retry_after_is_capped(self):
        make_request = MagicMock(side_effect=[self._throttled("3600"), _resp(200)])
        with patch("http_retry.time.sleep") as mock_sleep:
            call_with_retry(make_request)
        mock_sleep.assert_called_once_with(MAX_RETRY_AFTER)

    def test_non_numeric_retry_after_falls_back_to_backoff(self):
        make_request = MagicMock(side_effect=[
            self._throttled("Wed, 21 Oct 2026 07:28:00 GMT"), _resp(200),
        ])
        with patch("http_retry.time.sleep") as mock_sleep:
            call_with_retry(make_request)
        mock_sleep.assert_called_once_with(2)


class TestWithDefaultTimeout(unittest.TestCase):
    def test_sets_default_when_absent(self):
        kwargs = with_default_timeout({})
        self.assertEqual(kwargs["timeout"], DEFAULT_TIMEOUT)

    def test_does_not_override_explicit_timeout(self):
        kwargs = with_default_timeout({"timeout": 5})
        self.assertEqual(kwargs["timeout"], 5)

    def test_mutates_and_returns_same_dict(self):
        original = {}
        result = with_default_timeout(original)
        self.assertIs(result, original)


if __name__ == "__main__":
    unittest.main()
