"""Offline tests for the Teams provider. Every HTTP call is a fake; no
Graph, Entra, or Workflows endpoint is reached."""

import json
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import requests

import teams_client
from teams_client import (
    TeamsClient, TeamsError, TeamsOutcomeUnknown, TeamsTarget, build_client_for_instance,
    build_post, parse_targets,
)

WEBHOOK_URL = "https://prod-00.example-region.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
CHANNEL = TeamsTarget(name="general", kind="channel", team_id="team-1", channel_id="19:chan@thread.tacv2")
CHAT = TeamsTarget(name="crew", kind="chat", chat_id="19:chat@thread.v2")
TARGETS = {"general": CHANNEL, "crew": CHAT}


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = "" if body is None else json.dumps(body)

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """Returns queued responses (or raises queued exceptions) in order."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def _next(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def request(self, method, url, **kwargs):
        return self._next(method, url, **kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)


def _raw(message_id, text="Hello", *, kind="message", content_type="text", deleted=None, reply_to=None,
         subject=None):
    return {
        "id": message_id, "replyToId": reply_to, "messageType": kind, "deletedDateTime": deleted,
        "createdDateTime": "2026-11-20T10:00:00Z", "subject": subject,
        "webUrl": f"https://teams.example.invalid/l/message/{message_id}",
        "from": {"user": {"id": "user-1", "displayName": "Avery Example", "userIdentityType": "aadUser"}},
        "body": {"contentType": content_type, "content": text},
    }


def _graph_client(*responses, mode="graph_delegated", allow_send=True):
    session = FakeSession(*responses)
    token = MagicMock(return_value="token-1")
    client = TeamsClient(mode, TARGETS, token_source=token, allow_send=allow_send, session=session)
    return client, session, token


class TestTargets(unittest.TestCase):
    def test_parses_channel_and_chat_targets(self):
        targets = parse_targets({"targets": {
            "general": {"kind": "channel", "team_id": "t", "channel_id": "c"},
            "crew": {"kind": "chat", "chat_id": "x"},
        }}, "graph_app")
        self.assertEqual(targets["general"].team_id, "t")
        self.assertEqual(targets["crew"].kind, "chat")

    def test_webhook_mode_without_targets_gets_a_default_target(self):
        self.assertEqual(list(parse_targets({}, "workflow_webhook")), ["default"])

    def test_graph_targets_need_their_ids(self):
        for cfg in ({"kind": "channel", "team_id": "t"}, {"kind": "chat"}, {"kind": "group"}):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                parse_targets({"targets": {"x": cfg}}, "graph_delegated")

    def test_rejects_bad_names_unknown_keys_and_misplaced_webhooks(self):
        cases = [
            {"Bad Name": {"kind": "chat", "chat_id": "x"}},
            {"x": {"kind": "chat", "chat_id": "x", "extra": 1}},
            {"x": {"kind": "chat", "chat_id": "x", "webhook_url_env": "TEAMS_WEBHOOK_URL"}},
        ]
        with self.assertRaises(ValueError):
            parse_targets({"targets": {"a": {"kind": "channel"}, "b": {"kind": "chat"}}}, "workflow_webhook")
        for targets in cases:
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                parse_targets({"targets": targets}, "graph_app")
        with self.assertRaises(ValueError):
            parse_targets({"targets": {}}, "graph_app")


class TestBuildPost(unittest.TestCase):
    def test_webhook_text_becomes_a_simple_adaptive_card(self):
        payload = build_post("workflow_webhook", CHANNEL, "Report ready.", subject="Daily report")
        self.assertEqual(payload["type"], "message")
        attachment = payload["attachments"][0]
        self.assertEqual(attachment["contentType"], "application/vnd.microsoft.card.adaptive")
        self.assertIsNone(attachment["contentUrl"])
        card = attachment["content"]
        self.assertEqual(card["type"], "AdaptiveCard")
        self.assertEqual(card["version"], "1.4")
        self.assertEqual([block["text"] for block in card["body"]], ["Daily report", "Report ready."])
        self.assertTrue(all(block["wrap"] for block in card["body"]))

    def test_webhook_html_is_reduced_to_text(self):
        payload = build_post("workflow_webhook", CHANNEL, "<p>Line one</p><p>Line&nbsp;two</p>", body_format="html")
        self.assertEqual(payload["attachments"][0]["content"]["body"][0]["text"], "Line one\n\nLine two")

    def test_webhook_sends_a_given_card_as_is(self):
        card = {"type": "AdaptiveCard", "version": "1.4", "body": [{"type": "TextBlock", "text": "Hi"}]}
        payload = build_post("workflow_webhook", CHANNEL, "", card=card)
        self.assertIs(payload["attachments"][0]["content"], card)

    def test_webhook_refuses_mentions(self):
        with self.assertRaises(ValueError):
            build_post("workflow_webhook", CHANNEL, '<at id="0">Avery</at>', body_format="html",
                       mentions=[{"id": 0, "user_id": "u", "display_name": "Avery"}])

    def test_graph_channel_post_keeps_subject_and_html(self):
        payload = build_post("graph_delegated", CHANNEL, "<b>Hi</b>", body_format="html", subject="Shift change")
        self.assertEqual(payload, {"subject": "Shift change", "body": {"contentType": "html", "content": "<b>Hi</b>"}})

    def test_graph_chat_post_leads_with_the_subject(self):
        text = build_post("graph_delegated", CHAT, "Body", subject="Heads up")
        self.assertEqual(text, {"body": {"contentType": "text", "content": "Heads up\n\nBody"}})
        rich = build_post("graph_delegated", CHAT, "<p>Body</p>", body_format="html", subject="A & B")
        self.assertEqual(rich["body"]["content"], "<p><strong>A &amp; B</strong></p><p>Body</p>")

    def test_graph_mentions_are_built_from_tags_in_the_body(self):
        payload = build_post(
            "graph_delegated", CHANNEL, 'Please check, <at id="0">Avery Example</at>.', body_format="html",
            mentions=[{"id": 0, "user_id": "user-9", "display_name": "Avery Example"}])
        self.assertEqual(payload["mentions"], [{
            "id": 0, "mentionText": "Avery Example",
            "mentioned": {"user": {"id": "user-9", "displayName": "Avery Example", "userIdentityType": "aadUser"}},
        }])

    def test_graph_mentions_need_html_and_their_tag(self):
        mention = [{"id": 0, "user_id": "u", "display_name": "Avery"}]
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, '<at id="0">Avery</at>', mentions=mention)
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, "no tag", body_format="html", mentions=mention)
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, '<at id="0">Avery</at>', body_format="html",
                       mentions=mention + mention)

    def test_graph_card_is_an_attachment_referenced_from_the_body(self):
        card = {"type": "AdaptiveCard", "version": "1.4", "body": []}
        payload = build_post("graph_delegated", CHANNEL, "See <below>", card=card)
        attachment = payload["attachments"][0]
        self.assertEqual(attachment["contentType"], "application/vnd.microsoft.card.adaptive")
        self.assertEqual(json.loads(attachment["content"]), card)
        self.assertEqual(payload["body"]["contentType"], "html")
        self.assertEqual(payload["body"]["content"],
                         f'See &lt;below&gt;<attachment id="{attachment["id"]}"></attachment>')

    def test_refuses_empty_oversized_unknown_or_read_only(self):
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, "   ")
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, "x" * 30000)
        with self.assertRaises(ValueError):
            build_post("graph_delegated", CHANNEL, "x", body_format="markdown")
        with self.assertRaises(ValueError):
            build_post("workflow_webhook", CHANNEL, "", card={"type": "MessageCard"})
        with self.assertRaises(NotImplementedError):
            build_post("graph_app", CHANNEL, "x")


class TestWebhookPost(unittest.TestCase):
    def _client(self, *responses):
        session = FakeSession(*responses)
        return TeamsClient("workflow_webhook", {"default": TeamsTarget("default", "channel")},
                           webhook_urls={"default": WEBHOOK_URL}, session=session), session

    def test_posts_the_payload_to_the_webhook(self):
        client, session = self._client(FakeResponse(202))
        payload = build_post("workflow_webhook", client.target("default"), "Hi")
        result = client.post_message("default", payload)
        self.assertEqual(result, {"id": "", "web_link": "", "target": "default", "status": 202})
        self.assertEqual(session.calls[0]["url"], WEBHOOK_URL)
        self.assertEqual(session.calls[0]["json"], payload)
        self.assertIn("timeout", session.calls[0])

    def test_retries_a_throttled_post_after_retry_after(self):
        client, session = self._client(FakeResponse(429, headers={"Retry-After": "3"}), FakeResponse(202))
        with patch("http_retry.time.sleep") as sleep:
            client.post_message("default", {"type": "message", "attachments": []})
        sleep.assert_called_once_with(3.0)
        self.assertEqual(len(session.calls), 2)

    def test_a_server_error_is_not_retried_and_never_shows_the_url(self):
        client, session = self._client(FakeResponse(502, body={"error": WEBHOOK_URL}))
        with patch("http_retry.time.sleep") as sleep, self.assertRaises(TeamsError) as ctx:
            client.post_message("default", {"type": "message", "attachments": []})
        sleep.assert_not_called()
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(ctx.exception.status, 502)
        self.assertNotIn("SECRETSIG", str(ctx.exception))

    def test_a_dropped_connection_is_an_unknown_outcome_without_the_url(self):
        error = requests.exceptions.ConnectionError(f"Max retries exceeded with url: {WEBHOOK_URL}")
        client, session = self._client(error)
        with patch("http_retry.time.sleep"), self.assertRaises(TeamsOutcomeUnknown) as ctx:
            client.post_message("default", {"type": "message", "attachments": []})
        self.assertEqual(len(session.calls), 1)
        self.assertNotIn("SECRETSIG", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)

    def test_repeated_connect_timeouts_retry_then_fail_without_the_url(self):
        timeouts = [requests.exceptions.ConnectTimeout(f"timed out: {WEBHOOK_URL}") for _ in range(6)]
        client, session = self._client(*timeouts)
        with patch("http_retry.time.sleep"), self.assertRaises(TeamsOutcomeUnknown) as ctx:
            client.post_message("default", {"type": "message", "attachments": []})
        self.assertEqual(len(session.calls), 6)
        self.assertNotIn("SECRETSIG", str(ctx.exception))

    def test_webhook_mode_cannot_read(self):
        client, _ = self._client()
        with self.assertRaises(NotImplementedError):
            client.list_messages("default")
        self.assertEqual(client.CAPABILITIES, {"post_message", "adaptive_card"})


class TestGraphPost(unittest.TestCase):
    def test_posts_to_the_channel_messages_endpoint(self):
        client, session, _ = _graph_client(FakeResponse(201, body=_raw("1700")))
        result = client.post_message("general", {"body": {"contentType": "text", "content": "Hi"}})
        self.assertEqual(result["id"], "general/1700")
        call = session.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"],
                         "https://graph.microsoft.com/v1.0/teams/team-1/channels/19%3Achan%40thread.tacv2/messages")
        self.assertEqual(call["headers"]["Authorization"], "Bearer token-1")

    def test_posts_to_the_chat_messages_endpoint(self):
        client, session, _ = _graph_client(FakeResponse(201, body=_raw("1800")))
        client.post_message("crew", {"body": {"contentType": "text", "content": "Hi"}})
        self.assertEqual(session.calls[0]["url"],
                         "https://graph.microsoft.com/v1.0/chats/19%3Achat%40thread.v2/messages")

    def test_retries_only_throttling(self):
        client, session, _ = _graph_client(
            FakeResponse(429, headers={"Retry-After": "2"}), FakeResponse(201, body=_raw("1")))
        with patch("http_retry.time.sleep") as sleep:
            client.post_message("general", {"body": {"content": "Hi"}})
        sleep.assert_called_once_with(2.0)
        self.assertEqual(len(session.calls), 2)

        client, session, _ = _graph_client(FakeResponse(503, body={"error": {"code": "ServiceUnavailable"}}))
        with patch("http_retry.time.sleep") as sleep, self.assertRaises(TeamsError) as ctx:
            client.post_message("general", {"body": {"content": "Hi"}})
        sleep.assert_not_called()
        self.assertEqual(ctx.exception.status, 503)

    def test_a_read_timeout_is_an_unknown_outcome_and_not_retried(self):
        client, session, _ = _graph_client(requests.exceptions.ReadTimeout("slow"))
        with patch("http_retry.time.sleep"), self.assertRaises(TeamsOutcomeUnknown):
            client.post_message("general", {"body": {"content": "Hi"}})
        self.assertEqual(len(session.calls), 1)

    def test_refreshes_an_expired_token_once(self):
        expired = FakeResponse(401, body={"error": {"code": "InvalidAuthenticationToken"}})
        client, session, token = _graph_client(expired, FakeResponse(201, body=_raw("2")))
        token.side_effect = ["old", "new"]
        client.post_message("general", {"body": {"content": "Hi"}})
        self.assertEqual([c["headers"]["Authorization"] for c in session.calls], ["Bearer old", "Bearer new"])

    def test_forbidden_names_the_permission_setup(self):
        client, _, _ = _graph_client(FakeResponse(403, body={"error": {"code": "Forbidden", "message": "denied"}}))
        with self.assertRaises(TeamsError) as ctx:
            client.post_message("general", {"body": {"content": "Hi"}})
        self.assertEqual(ctx.exception.code, "Forbidden")
        self.assertIn("permissions", str(ctx.exception))

    def test_delegated_without_send_rights_and_app_mode_cannot_post(self):
        client, _, _ = _graph_client(allow_send=False)
        self.assertNotIn("post_message", client.CAPABILITIES)
        with self.assertRaises(NotImplementedError):
            client.post_message("general", {})
        app, _, _ = _graph_client(mode="graph_app")
        self.assertEqual(app.CAPABILITIES, {"list", "get", "get_body"})
        with self.assertRaises(NotImplementedError):
            app.post_message("general", {})


class TestGraphRead(unittest.TestCase):
    def test_lists_a_channel_across_pages_skipping_system_and_deleted_messages(self):
        next_link = "https://graph.microsoft.com/v1.0/teams/team-1/channels/c/messages?$skiptoken=abc"
        client, session, _ = _graph_client(
            FakeResponse(200, body={"value": [
                _raw("3", "<p>Third</p>", content_type="html", subject="Topic"),
                _raw("2", kind="systemEventMessage"),
                _raw("1b", deleted="2026-11-20T11:00:00Z"),
            ], "@odata.nextLink": next_link}),
            FakeResponse(200, body={"value": [_raw("1"), _raw("0")]}),
            mode="graph_app",
        )
        messages = client.list_messages("general", top=2)
        self.assertEqual([m.id for m in messages], ["general/3", "general/1"])
        self.assertEqual(session.calls[0]["params"], {"$top": 2})
        self.assertEqual(session.calls[1]["url"], next_link)
        self.assertIsNone(session.calls[1]["params"])
        first = messages[0]
        self.assertEqual((first.subject, first.from_name, first.from_address), ("Topic", "Avery Example", "user-1"))
        self.assertEqual(first.body_preview, "Third")
        self.assertEqual(first.conversation_id, "general/3")
        self.assertTrue(first.is_read)

    def test_lists_a_chat_newest_first(self):
        client, session, _ = _graph_client(FakeResponse(200, body={"value": [_raw("9")]}), mode="graph_app")
        messages = client.list_messages("crew", top=120)
        self.assertEqual(session.calls[0]["params"], {"$top": 50, "$orderby": "createdDateTime desc"})
        self.assertEqual(messages[0].conversation_id, CHAT.chat_id)

    def test_reads_retry_server_errors(self):
        client, session, _ = _graph_client(
            FakeResponse(503), FakeResponse(200, body={"value": []}), mode="graph_app")
        with patch("http_retry.time.sleep"):
            self.assertEqual(client.list_messages("general"), [])
        self.assertEqual(len(session.calls), 2)

    def test_unread_only_and_mark_read_are_not_supported(self):
        client, _, _ = _graph_client(mode="graph_app")
        with self.assertRaises(NotImplementedError):
            client.list_messages("general", unread_only=True)
        with self.assertRaises(NotImplementedError):
            client.mark_as_read("general/1")

    def test_unknown_target_and_bad_top(self):
        client, _, _ = _graph_client(mode="graph_app")
        with self.assertRaises(ValueError):
            client.list_messages("missing")
        with self.assertRaises(ValueError):
            client.list_messages("general", top=0)
        self.assertEqual(client.find_folder_id(["general"]), "general")
        self.assertIsNone(client.find_folder_id(["Inbox", "general"]))

    def test_gets_one_message_and_its_text(self):
        reply = _raw("5", "<div>Line<br>two</div>", content_type="html", reply_to="4")
        client, session, _ = _graph_client(FakeResponse(200, body=reply), FakeResponse(200, body=reply),
                                           mode="graph_app")
        message = client.get_message("general/5")
        self.assertEqual(message.conversation_id, "general/4")
        self.assertTrue(session.calls[0]["url"].endswith("/messages/5"))
        self.assertEqual(client.get_message_body_text("general/5"), "Line\ntwo")

    def test_rejects_a_malformed_message_id(self):
        client, _, _ = _graph_client(mode="graph_app")
        for bad in ("5", "general/", "general/5/6", "missing/5"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.get_message(bad)


class TestBuildClient(unittest.TestCase):
    def test_webhook_instance_reads_the_url_secret_and_checks_its_host(self):
        with patch.object(teams_client.connector_loader, "resolve_secret", return_value=WEBHOOK_URL) as secret:
            client = build_client_for_instance({"mode": "workflow_webhook", "webhook_url_env": "TEAMS_WEBHOOK_URL"})
        secret.assert_called_once_with("TEAMS_WEBHOOK_URL")
        self.assertEqual(client.mode, "workflow_webhook")
        for url in ("http://prod-00.example-region.logic.azure.com/x", "https://attacker.example.com/x"):
            with self.subTest(url=url), \
                    patch.object(teams_client.connector_loader, "resolve_secret", return_value=url), \
                    self.assertRaises(ValueError) as ctx:
                build_client_for_instance({"mode": "workflow_webhook", "webhook_url_env": "TEAMS_WEBHOOK_URL"})
            self.assertNotIn(url, str(ctx.exception))

    def test_webhook_hosts_can_be_widened_and_the_target_named(self):
        with patch.object(teams_client.connector_loader, "resolve_secret", return_value="https://hooks.example.net/a"):
            client = build_client_for_instance({
                "mode": "workflow_webhook", "webhook_url_env": "TEAMS_WEBHOOK_URL_OPS",
                "webhook_hosts": [".logic.azure.com", "hooks.example.net"],
                "targets": {"ops": {"kind": "chat"}},
            })
        self.assertEqual(list(client.targets), ["ops"])
        self.assertEqual(client._webhook_urls, {"ops": "https://hooks.example.net/a"})

    def test_missing_secrets_and_modes_are_reported(self):
        with patch.object(teams_client.connector_loader, "resolve_secret", return_value=None):
            with self.assertRaises(ValueError):
                build_client_for_instance({"mode": "workflow_webhook", "webhook_url_env": "TEAMS_WEBHOOK_URL"})
            with self.assertRaises(ValueError):
                build_client_for_instance({"mode": "workflow_webhook"})
            with self.assertRaises(ValueError):
                build_client_for_instance({
                    "mode": "graph_app", "tenant_id": "t", "client_id": "c", "client_secret_env": "GRAPH_SECRET",
                    "targets": {"general": {"kind": "chat", "chat_id": "x"}}})
        with self.assertRaises(ValueError):
            build_client_for_instance({"mode": "bot"})
        with self.assertRaises(ValueError):
            build_client_for_instance({"mode": "graph_app", "targets": {"g": {"kind": "chat", "chat_id": "x"}}})

    def test_graph_app_is_read_only(self):
        cfg = {"mode": "graph_app", "tenant_id": "t", "client_id": "c", "client_secret_env": "GRAPH_SECRET",
               "targets": {"general": {"kind": "chat", "chat_id": "x"}}}
        with self.assertRaises(ValueError):
            build_client_for_instance({**cfg, "allow_send": True})
        with patch.object(teams_client.connector_loader, "resolve_secret", return_value="s"):
            client = build_client_for_instance(cfg)
        self.assertEqual(client.CAPABILITIES, {"list", "get", "get_body"})

    def _delegated(self, cfg, interactive=False):
        fake_auth = MagicMock()
        module = types.SimpleNamespace(DelegatedGraphAuth=MagicMock(return_value=fake_auth))
        with patch.dict(sys.modules, {"onenote_delegated_auth": module}):
            client = build_client_for_instance(cfg, interactive=interactive)
        return client, module.DelegatedGraphAuth, fake_auth

    def test_delegated_asks_only_for_the_scopes_its_targets_need(self):
        base = {"mode": "graph_delegated", "tenant_id": "t", "client_id": "c", "account": "avery@example.com",
                "targets": {"general": {"kind": "channel", "team_id": "t1", "channel_id": "c1"}}}
        client, auth_class, _ = self._delegated(base)
        args, kwargs = auth_class.call_args
        self.assertEqual(args, ("t", "c", "avery@example.com"))
        self.assertEqual(kwargs["scopes"], ["https://graph.microsoft.com/ChannelMessage.Read.All"])
        self.assertEqual((kwargs["cache_name"], kwargs["label"]), ("teams", "Teams"))
        self.assertNotIn("post_message", client.CAPABILITIES)

        both = {**base, "allow_send": True, "read": False,
                "targets": {**base["targets"], "crew": {"kind": "chat", "chat_id": "x"}}}
        client, auth_class, _ = self._delegated(both)
        self.assertEqual(auth_class.call_args.kwargs["scopes"], [
            "https://graph.microsoft.com/ChannelMessage.Send", "https://graph.microsoft.com/ChatMessage.Send"])
        self.assertIn("post_message", client.CAPABILITIES)
        with self.assertRaises(ValueError):
            self._delegated({**base, "read": False})

    def test_hub_requests_never_start_a_device_code_sign_in(self):
        cfg = {"mode": "graph_delegated", "tenant_id": "t", "client_id": "c",
               "targets": {"crew": {"kind": "chat", "chat_id": "x"}}}
        client, _, auth = self._delegated(cfg, interactive=False)
        auth.account_hint = None
        auth.app.get_accounts.return_value = []
        with self.assertRaises(TeamsError):
            client._acquire_token()
        auth.token.assert_not_called()

        auth.app.get_accounts.return_value = [{"username": "avery@example.com"}]
        auth.app.acquire_token_silent.return_value = {"access_token": "cached"}
        self.assertEqual(client._acquire_token(), "cached")
        auth._save_cache.assert_called_once_with()

        client, _, auth = self._delegated(cfg, interactive=True)
        auth.token.return_value = "interactive"
        self.assertEqual(client._acquire_token(), "interactive")


if __name__ == "__main__":
    unittest.main()
