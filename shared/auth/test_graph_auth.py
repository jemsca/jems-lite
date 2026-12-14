
import unittest
from unittest.mock import MagicMock, patch

from graph_auth import GraphAuth, request_with_refresh
from http_retry import DEFAULT_TIMEOUT


class TestGraphAuth(unittest.TestCase):
    def test_token_success(self):
        with patch("graph_auth.requests.post") as post:
            post.return_value = MagicMock(
                ok=True, status_code=200,
                json=lambda: {"access_token": "tok-1"})
            auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1")
            self.assertEqual(auth.token(), "tok-1")

    def test_token_error_raises_with_description(self):
        with patch("graph_auth.requests.post") as post:
            post.return_value = MagicMock(
                ok=False, status_code=401, text="bad",
                json=lambda: {
                    "error": "invalid_client", "error_description": "bad secret",
                })
            auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="bad")
            with self.assertRaises(RuntimeError) as ctx:
                auth.token()
            self.assertIn("bad secret", str(ctx.exception))

    def test_passes_shared_default_timeout_to_token_request(self):
        with patch("graph_auth.requests.post") as post:
            post.return_value = MagicMock(
                ok=True, status_code=200,
                json=lambda: {"access_token": "tok-1"})
            GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1").token()
        _, kwargs = post.call_args
        self.assertEqual(kwargs["timeout"], DEFAULT_TIMEOUT)

    def test_authority_built_from_tenant_id(self):
        auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1")
        self.assertEqual(auth.authority, "https://login.microsoftonline.com/t1")
        self.assertEqual(auth.scopes, ["https://graph.microsoft.com/.default"])

    def test_another_api_passes_its_own_scope(self):
        scope = "https://analysis.windows.net/powerbi/api/.default"
        with patch("graph_auth.requests.post") as post:
            post.return_value = MagicMock(ok=True, status_code=200, json=lambda: {"access_token": "tok-1"})
            GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1", scopes=[scope]).token()
        self.assertEqual(post.call_args.kwargs["data"]["scope"], scope)

    def test_shared_request_refreshes_once_for_invalid_authentication_token(self):
        auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1")
        expired = MagicMock(status_code=401)
        expired.json.return_value = {
            "error": {"code": "InvalidAuthenticationToken"},
        }
        success = MagicMock(status_code=200)
        send = MagicMock(side_effect=[expired, success])
        with patch.object(auth, "token", return_value="new-token") as token:
            response, current_token = request_with_refresh(auth.token, "old-token", send)

        self.assertIs(response, success)
        self.assertEqual(current_token, "new-token")
        token.assert_called_once_with()
        self.assertEqual([call.args[0] for call in send.call_args_list], ["old-token", "new-token"])

    def test_shared_request_does_not_refresh_for_other_unauthorized_errors(self):
        auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1")
        denied = MagicMock(status_code=401)
        denied.json.return_value = {"error": {"code": "AccessDenied"}}
        send = MagicMock(return_value=denied)
        with patch.object(auth, "token") as token:
            response, current_token = request_with_refresh(auth.token, "old-token", send)

        self.assertIs(response, denied)
        self.assertEqual(current_token, "old-token")
        token.assert_not_called()
        send.assert_called_once_with("old-token")

    def test_shared_request_acquires_initial_token_lazily(self):
        auth = GraphAuth(tenant_id="t1", client_id="c1", client_secret="s1")
        success = MagicMock(status_code=200)
        send = MagicMock(return_value=success)
        with patch.object(auth, "token", return_value="new-token") as token:
            response, current_token = request_with_refresh(auth.token, None, send)

        self.assertIs(response, success)
        self.assertEqual(current_token, "new-token")
        token.assert_called_once_with()
        send.assert_called_once_with("new-token")

    def test_shared_request_can_narrow_retried_statuses_for_a_write(self):
        unavailable = MagicMock(status_code=503, headers={})
        send = MagicMock(return_value=unavailable)
        with patch("http_retry.time.sleep") as sleep:
            response, _ = request_with_refresh(
                lambda: "tok", "tok", send, retryable_statuses=(429,))
        self.assertIs(response, unavailable)
        send.assert_called_once_with("tok")
        sleep.assert_not_called()

    def test_shared_request_still_retries_a_narrowed_status(self):
        throttled = MagicMock(status_code=429, headers={"Retry-After": "1"})
        success = MagicMock(status_code=201)
        send = MagicMock(side_effect=[throttled, success])
        with patch("http_retry.time.sleep") as sleep:
            response, _ = request_with_refresh(
                lambda: "tok", "tok", send, retryable_statuses=(429,))
        self.assertIs(response, success)
        sleep.assert_called_once_with(1.0)


if __name__ == "__main__":
    unittest.main()
