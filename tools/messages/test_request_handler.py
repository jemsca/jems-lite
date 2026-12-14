"""Offline tests for the messages tool's hub request handler."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import request_handler


def _message(message_id):
    return SimpleNamespace(
        id=message_id,
        subject="Subject",
        from_address="sender@example.invalid",
        from_name="Sender",
        received_at="2026-09-28T12:00:00Z",
        is_read=False,
        conversation_id="conversation-1",
        web_link="https://example.invalid/message",
        body_preview="Preview",
        cc_addresses=["cc@example.invalid"],
        to_addresses=["to@example.invalid"],
    )


class TestRequestHandler(unittest.TestCase):
    def setUp(self):
        self.request = {
            "protocol": "jems.request.v1",
            "request_id": "request-1",
            "client": "example",
            "caller": "register",
            "capability": "messages.create_draft",
            "input": {
                "to": ["registrant@example.invalid"],
                "subject": "Registration follow-up",
                "body": "Draft text.",
            },
        }

    def test_creates_only_a_draft_using_hub_resolved_instance(self):
        with patch.object(request_handler.mail_ops, "create_draft", return_value="draft-1") as create:
            response = request_handler.handle_request(self.request, "admin")
        self.assertEqual(response, {
            "protocol": "jems.response.v1",
            "request_id": "request-1",
            "status": "succeeded",
            "result": {"draft_id": "draft-1"},
        })
        create.assert_called_once_with(
            "example", "admin", ["registrant@example.invalid"], "Registration follow-up", "Draft text.",
            attachments=None,
        )

    def test_creates_draft_with_bounded_attachments(self):
        request = {
            **self.request,
            "input": {
                **self.request["input"],
                "attachments": [{
                    "name": "receipt.pdf",
                    "content_type": "application/pdf",
                    "content_base64": "JVBERg==",
                }],
            },
        }
        with patch.object(request_handler.mail_ops, "create_draft", return_value="draft-2") as create:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"draft_id": "draft-2"})
        create.assert_called_once_with(
            "example", "admin", ["registrant@example.invalid"],
            "Registration follow-up", "Draft text.",
            attachments=[{
                "name": "receipt.pdf",
                "content_type": "application/pdf",
                "content_base64": "JVBERg==",
            }],
        )

    def test_creates_reply_draft_with_thread_signature_and_recipient_overrides(self):
        request = {
            **self.request,
            "capability": "messages.create_reply_draft",
            "input": {
                "message_id": "message-1",
                "comment": "Reply text.",
                "signature_profile": "administrator_full",
                "to": ["member@example.invalid"],
                "cc": ["registrar@example.invalid"],
            },
        }
        with patch.object(request_handler.mail_ops, "create_reply_draft", return_value="draft-2") as create:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"draft_id": "draft-2"})
        create.assert_called_once_with(
            "example", "admin", "message-1", "Reply text.",
            signature_profile="administrator_full",
            to_addresses=["member@example.invalid"],
            cc_addresses=["registrar@example.invalid"],
        )

    def test_creates_html_reply_draft(self):
        html_body = '<p>Hi Jane,</p><p><a href="https://example.invalid/faq">FAQ</a></p>'
        request = {
            **self.request,
            "capability": "messages.create_reply_draft",
            "input": {
                "message_id": "message-1",
                "comment": html_body,
                "body_format": "html",
            },
        }
        with patch.object(request_handler.mail_ops, "create_reply_draft", return_value="draft-2") as create:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        create.assert_called_once_with(
            "example", "admin", "message-1", html_body,
            signature_profile=None, to_addresses=None, cc_addresses=None,
            body_format="html",
        )

    def test_register_can_delete_only_a_verified_draft_through_messages(self):
        request = {
            **self.request,
            "capability": "messages.delete_draft",
            "input": {"message_id": "draft-1"},
        }
        with patch.object(request_handler.mail_ops, "delete_draft") as delete:
            response = request_handler.handle_request(request, "info")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"deleted": True})
        delete.assert_called_once_with("example", "info", "draft-1")

    def test_rejects_unknown_operation_and_extra_input_without_calling_messages(self):
        with patch.object(request_handler.mail_ops, "create_draft") as create, \
             patch.object(request_handler.mail_ops, "create_reply_draft") as create_reply:
            unknown = request_handler.handle_request({**self.request, "capability": "messages.send"}, "admin")
            extra = request_handler.handle_request({
                **self.request,
                "capability": "messages.create_reply_draft",
                "input": {**self.request["input"], "instance": "other"},
            }, "admin")
        self.assertEqual(unknown["error"]["code"], "UNKNOWN_CAPABILITY")
        self.assertEqual(extra["error"]["code"], "INVALID_INPUT")
        create.assert_not_called()
        create_reply.assert_not_called()

    def test_sends_only_a_committed_configured_gravity_forms_notification(self):
        request = {
            **self.request,
            "capability": "messages.send_notification",
            "input": {
                "entry_id": "12345",
                "notification_type": "payment_confirmation",
                "commit": True,
            },
        }
        notification_client = MagicMock()
        instance_config = {"connector": "gravity-forms", "site": "https://example.invalid"}
        with patch.object(
            request_handler, "_messages_instance_config", return_value=instance_config,
        ) as get_config, patch.object(
            request_handler.connector_loader, "build_client", return_value=(notification_client, None),
        ) as build:
            response = request_handler.handle_request(request, "gf_notifications")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"sent": True})
        get_config.assert_called_once_with("example", "gf_notifications")
        build.assert_called_once_with("gravity-forms", instance_config)
        notification_client.send_notification.assert_called_once_with(
            "12345", "payment_confirmation",
        )

    def test_sends_a_generic_rendered_notification_for_a_non_gravity_forms_instance(self):
        request = {
            **self.request,
            "capability": "messages.send_notification",
            "input": {
                "notification_type": "payment_confirmation",
                "commit": True,
                "recipient": "member@example.invalid",
                "merge_values": {"first_name": "Jane", "amount": "45.00"},
            },
        }
        instance_config = {"connector": "outlook"}
        with patch.object(
            request_handler, "_messages_instance_config", return_value=instance_config,
        ), patch.object(
            request_handler.notification_templates, "render_notification",
            return_value=("Payment received", "Thanks Jane for your $45.00"),
        ) as render, patch.object(
            request_handler.mail_ops, "send_message", return_value="emailed",
        ) as send:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"sent": True})
        render.assert_called_once_with(
            "example", "payment_confirmation", {"first_name": "Jane", "amount": "45.00"},
        )
        send.assert_called_once_with(
            "example", "admin", ["member@example.invalid"],
            "Payment received", "Thanks Jane for your $45.00", commit=True,
        )

    def test_generic_notification_rejects_entry_id_and_requires_recipient_and_merge_values(self):
        instance_config = {"connector": "outlook"}
        with patch.object(request_handler, "_messages_instance_config", return_value=instance_config), \
             patch.object(request_handler.mail_ops, "send_message") as send:
            missing_recipient = request_handler.handle_request({
                **self.request, "capability": "messages.send_notification",
                "input": {"notification_type": "payment_confirmation", "commit": True, "merge_values": {}},
            }, "admin")
            has_entry_id = request_handler.handle_request({
                **self.request, "capability": "messages.send_notification",
                "input": {
                    "notification_type": "payment_confirmation", "commit": True,
                    "recipient": "member@example.invalid", "merge_values": {}, "entry_id": "1",
                },
            }, "admin")
        self.assertEqual(missing_recipient["error"]["code"], "INVALID_INPUT")
        self.assertEqual(has_entry_id["error"]["code"], "INVALID_INPUT")
        send.assert_not_called()

    def test_composed_send_preserves_bcc_attachment_and_html_fields(self):
        request = {
            **self.request,
            "capability": "messages.send_message",
            "input": {
                "to": ["leader@example.invalid"],
                "cc": ["registrar@example.invalid"],
                "bcc": ["treasurer@example.invalid"],
                "subject": "Band list",
                "body": "<p>Attached.</p>",
                "body_format": "html",
                "commit": True,
                "attachments": [{
                    "name": "bands.csv", "content_base64": "YjEsYjI=", "content_type": "text/csv",
                }],
            },
        }
        with patch.object(request_handler.mail_ops, "send_message", return_value="emailed") as send:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"message": "emailed"})
        send.assert_called_once_with(
            "example", "admin", ["leader@example.invalid"], "Band list", "<p>Attached.</p>",
            cc_addresses=["registrar@example.invalid"],
            bcc_addresses=["treasurer@example.invalid"],
            attachments=request["input"]["attachments"], body_format="html", commit=True,
        )

    def test_composed_send_accepts_tree_caller(self):
        request = {
            **self.request, "caller": "tree",
            "capability": "messages.send_message",
            "input": {
                "to": ["family@example.invalid"], "subject": "Birthdays", "body": "Body", "commit": True,
            },
        }
        with patch.object(request_handler.mail_ops, "send_message", return_value="emailed") as send:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        send.assert_called_once()

    def test_composed_send_rejects_wrong_caller_and_malformed_attachment(self):
        request = {
            **self.request,
            "capability": "messages.send_message",
            "input": {
                "to": ["leader@example.invalid"], "subject": "Subject", "body": "Body", "commit": True,
            },
        }
        with patch.object(request_handler.mail_ops, "send_message") as send:
            wrong_caller = request_handler.handle_request({**request, "caller": "go"}, "admin")
            malformed = request_handler.handle_request({
                **request, "input": {**request["input"], "attachments": [{"bad": "shape"}]},
            }, "admin")
        self.assertEqual(wrong_caller["error"]["code"], "INVALID_INPUT")
        self.assertEqual(malformed["error"]["code"], "INVALID_INPUT")
        send.assert_not_called()

    def _post_request(self, **input_overrides):
        return {
            **self.request, "caller": "share", "capability": "messages.post_message",
            "input": {"target": "general", "body": "Report ready.", "commit": False, **input_overrides},
        }

    def test_post_message_dry_run_and_commit_reach_mail_ops(self):
        preview = {"mode": "workflow_webhook", "target": "general", "committed": False, "payload": {}}
        with patch.object(request_handler.mail_ops, "post_message", return_value=preview) as post:
            response = request_handler.handle_request(self._post_request(subject="Daily"), "teams")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"post": preview})
        post.assert_called_once_with(
            "example", "teams", "general", "Report ready.", body_format="text", subject="Daily",
            mentions=None, card=None, commit=False,
        )
        mentions = [{"id": 0, "user_id": "user-1", "display_name": "Avery Example"}]
        card = {"type": "AdaptiveCard", "version": "1.4", "body": []}
        with patch.object(request_handler.mail_ops, "post_message", return_value={"committed": True}) as post:
            response = request_handler.handle_request(self._post_request(
                body='<at id="0">Avery Example</at>', body_format="html", mentions=mentions,
                card=card, commit=True), "teams")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(post.call_args.kwargs["mentions"], mentions)
        self.assertEqual(post.call_args.kwargs["card"], card)
        self.assertTrue(post.call_args.kwargs["commit"])

    def test_post_message_rejects_callers_and_bad_input(self):
        bad_inputs = [
            {"target": "Not An Id"},
            {"body": "x" * 28001},
            {"body_format": "markdown"},
            {"commit": "yes"},
            {"subject": "s" * 256},
            {"mentions": [{"id": 0, "user_id": "u"}]},
            {"mentions": [{"id": 20, "user_id": "u", "display_name": "A"}]},
            {"card": {"type": "MessageCard"}},
            {"to": ["someone@example.invalid"]},
        ]
        with patch.object(request_handler.mail_ops, "post_message") as post:
            for caller in ("go", "register"):
                wrong_caller = request_handler.handle_request({**self._post_request(), "caller": caller}, "teams")
                self.assertEqual(wrong_caller["error"]["code"], "INVALID_CALLER")
            for overrides in bad_inputs:
                with self.subTest(overrides=overrides):
                    response = request_handler.handle_request(self._post_request(**overrides), "teams")
                    self.assertEqual(response["error"]["code"], "INVALID_INPUT")
            missing = self._post_request()
            del missing["input"]["commit"]
            self.assertEqual(request_handler.handle_request(missing, "teams")["error"]["code"], "INVALID_INPUT")
        post.assert_not_called()

    def test_post_message_maps_provider_errors(self):
        teams = request_handler.mail_ops.teams_client
        cases = [
            (NotImplementedError("read-only"), "rejected", "CAPABILITY_UNAVAILABLE"),
            (PermissionError("posting is disabled"), "rejected", "OPERATION_REJECTED"),
            (ValueError("no target"), "rejected", "OPERATION_REJECTED"),
            (teams.TeamsOutcomeUnknown("dropped"), "failed", "OUTCOME_UNKNOWN"),
            (teams.TeamsError("refused (502)", 502), "failed", "OPERATION_FAILED"),
        ]
        for error, status, code in cases:
            with self.subTest(error=error), \
                    patch.object(request_handler.mail_ops, "post_message", side_effect=error):
                response = request_handler.handle_request(self._post_request(commit=True), "teams")
            self.assertEqual((response["status"], response["error"]["code"]), (status, code))
            self.assertFalse(response["error"]["retryable"])

    def test_list_folder_reports_unread_only_on_teams_as_unavailable(self):
        request = {**self.request, "capability": "messages.list_folder", "input": {
            "folder": "general", "unread_only": True, "top": 10, "include_flagged": False}}
        with patch.object(request_handler.mail_ops, "find_folder_messages",
                          side_effect=NotImplementedError("no read state")):
            response = request_handler.handle_request(request, "teams")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")

    def test_notification_client_uses_only_the_named_client_instance(self):
        config = {
            "tools": {"messages": {"instances": {
                "gf_notifications": {
                    "connector": "gravity-forms",
                    "site": "https://example.invalid",
                    "notification_types": {"payment_confirmation": "notification-id"},
                },
            }}},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "example" / "jems.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with patch.object(request_handler, "CLIENTS_ROOT", Path(temp_dir)):
                result = request_handler._messages_instance_config("example", "gf_notifications")
        self.assertEqual(result, config["tools"]["messages"]["instances"]["gf_notifications"])

    def test_notification_rejects_non_register_callers_before_client_construction(self):
        request = {
            **self.request,
            "caller": "go",
            "capability": "messages.send_notification",
            "input": {
                "entry_id": "12345",
                "notification_type": "payment_confirmation",
                "commit": True,
            },
        }
        with patch.object(request_handler, "_messages_instance_config") as get_config:
            response = request_handler.handle_request(request, "gf_notifications")
        self.assertEqual(response["error"]["code"], "INVALID_CALLER")
        get_config.assert_not_called()

    def test_notification_input_requires_numeric_entry_and_commit(self):
        request = {
            **self.request,
            "capability": "messages.send_notification",
            "input": {
                "entry_id": "../123",
                "notification_type": "payment_confirmation",
                "commit": True,
            },
        }
        instance_config = {"connector": "gravity-forms", "site": "https://example.invalid"}
        with patch.object(request_handler, "_messages_instance_config", return_value=instance_config), \
             patch.object(request_handler.connector_loader, "build_client") as build:
            invalid_id = request_handler.handle_request(request, "gf_notifications")
            request["input"]["entry_id"] = "١٢٣"
            unicode_id = request_handler.handle_request(request, "gf_notifications")
            request["input"] = {
                "entry_id": "123",
                "notification_type": "payment_confirmation",
                "commit": False,
            }
            dry_run = request_handler.handle_request(request, "gf_notifications")
        self.assertEqual(invalid_id["error"]["code"], "INVALID_INPUT")
        self.assertEqual(unicode_id["error"]["code"], "INVALID_INPUT")
        self.assertEqual(dry_run["error"]["code"], "INVALID_INPUT")
        build.assert_not_called()
        build.assert_not_called()

    def test_requires_a_hub_resolved_instance(self):
        with patch.dict("os.environ", {request_handler.TARGET_INSTANCE_ENV: ""}):
            response = request_handler.handle_request(self.request)
        self.assertEqual(response["error"]["code"], "INVALID_TARGET")

    def test_unsupported_provider_is_a_structured_rejection(self):
        with patch.object(
            request_handler.mail_ops, "create_draft", side_effect=NotImplementedError,
        ):
            response = request_handler.handle_request(self.request, "admin")
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")

    def test_sweeps_messages_using_only_hub_resolved_instance(self):
        request = {
            **self.request,
            "capability": "messages.sweep_messages",
            "route": "personal_mail",
            "input": {"folder": ["INBOX"], "unread_only": True, "top": 25},
        }
        messages = [{"id": "message-1", "subject": "Hello"}]
        with patch.object(request_handler.mail_ops, "sweep_messages", return_value=messages) as sweep:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"messages": messages})
        sweep.assert_called_once_with(
            "example", "personal", ["INBOX"], unread_only=True, top=25,
        )

    def test_sweeps_the_root_inbox_with_an_empty_folder_path(self):
        request = {
            **self.request,
            "capability": "messages.sweep_messages",
            "input": {"folder": [], "unread_only": False, "top": 25},
        }
        messages = [{"id": "message-1", "subject": "Hello"}]
        with patch.object(request_handler.mail_ops, "sweep_messages", return_value=messages) as sweep:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["status"], "succeeded")
        sweep.assert_called_once_with("example", "personal", [], unread_only=False, top=25)

    def test_marks_a_bounded_batch_read_and_rejects_invalid_sweep_values(self):
        request = {
            **self.request,
            "capability": "messages.mark_read",
            "input": {"message_ids": ["message-1", "message-2"]},
        }
        with patch.object(request_handler.mail_ops, "mark_messages_read") as mark_read:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"marked_count": 2})
        mark_read.assert_called_once_with("example", "personal", ["message-1", "message-2"])
        with patch.object(request_handler.mail_ops, "sweep_messages") as sweep:
            invalid = request_handler.handle_request({
                **self.request,
                "capability": "messages.sweep_messages",
                "input": {"folder": ["INBOX"], "unread_only": 1, "top": 10},
            }, "personal")
        self.assertEqual(invalid["error"]["code"], "INVALID_INPUT")
        sweep.assert_not_called()

    def test_lists_folder_messages_and_merges_flagged_without_duplicates(self):
        request = {
            **self.request,
            "capability": "messages.list_folder",
            "input": {
                "folder": ["Registration", "Admin"],
                "unread_only": True,
                "top": 50,
                "include_flagged": True,
            },
        }
        with patch.object(
            request_handler.mail_ops, "find_folder_messages",
            return_value=[_message("message-1")],
        ) as list_messages, patch.object(
            request_handler.mail_ops, "find_flagged_messages",
            return_value=[_message("message-1"), _message("message-2")],
        ) as list_flagged:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual([message["id"] for message in response["result"]["messages"]],
                         ["message-1", "message-2"])
        self.assertEqual(response["result"]["messages"][0]["to_addresses"], ["to@example.invalid"])
        list_messages.assert_called_once_with(
            "example", "admin", ["Registration", "Admin"], unread_only=True, top=50,
        )
        list_flagged.assert_called_once_with(
            "example", "admin", ["Registration", "Admin"], top=50,
        )

    def test_reads_message_body_and_searches_conversation(self):
        get = {**self.request, "capability": "messages.get_message",
               "input": {"message_id": "message-1"}}
        body = {**self.request, "capability": "messages.get_message_body",
                "input": {"message_id": "message-1"}}
        search = {
            **self.request,
            "capability": "messages.search_conversation",
            "input": {"folder": "sentitems", "conversation_id": "conversation-1", "top": 10},
        }
        with patch.object(request_handler.mail_ops, "get_message", return_value=_message("message-1")), \
             patch.object(request_handler.mail_ops, "get_message_body_text", return_value="Full body"), \
             patch.object(request_handler.mail_ops, "search_messages_by_conversation",
                          return_value=[_message("message-2")]) as search_messages:
            get_response = request_handler.handle_request(get, "admin")
            body_response = request_handler.handle_request(body, "admin")
            search_response = request_handler.handle_request(search, "admin")
        self.assertEqual(get_response["result"]["message"]["id"], "message-1")
        self.assertEqual(body_response["result"], {"body": "Full body"})
        self.assertEqual(search_response["result"]["messages"][0]["id"], "message-2")
        search_messages.assert_called_once_with(
            "example", "admin", "sentitems", "conversation-1", top=10,
        )

    def test_reads_message_attachments_for_register_go_and_bookkeeping_only(self):
        request = {
            **self.request,
            "capability": "messages.get_message_attachments",
            "input": {"message_id": "message-1"},
        }
        attachment = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "receipt.pdf",
            "contentType": "application/pdf",
            "contentBytes": "JVBERg==",
        }
        with patch.object(
            request_handler.mail_ops, "get_message_attachments", return_value=[attachment],
        ) as get_attachments:
            response = request_handler.handle_request(request, "admin")
            go_response = request_handler.handle_request({**request, "caller": "go"}, "admin")
            bookkeeping_response = request_handler.handle_request({**request, "caller": "bookkeeping"}, "admin")
            forbidden = request_handler.handle_request({**request, "caller": "accounts"}, "admin")
        self.assertEqual(response["result"]["attachments"], [{
            "name": "receipt.pdf",
            "content_type": "application/pdf",
            "content_base64": "JVBERg==",
        }])
        self.assertEqual(go_response["result"]["attachments"], response["result"]["attachments"])
        self.assertEqual(bookkeeping_response["result"]["attachments"], response["result"]["attachments"])
        self.assertEqual(forbidden["error"]["code"], "INVALID_INPUT")
        self.assertEqual(get_attachments.call_count, 3)

    def test_reads_an_already_normalized_gmail_shaped_attachment(self):
        request = {
            **self.request,
            "caller": "go",
            "capability": "messages.get_message_attachments",
            "input": {"message_id": "message-1"},
        }
        attachment = {"name": "photo.jpg", "content_type": "image/jpeg", "content_base64": "Yml0cw=="}
        with patch.object(
            request_handler.mail_ops, "get_message_attachments", return_value=[attachment],
        ):
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"]["attachments"], [attachment])

    def test_rejects_oversized_or_non_file_attachments(self):
        request = {
            **self.request,
            "capability": "messages.get_message_attachments",
            "input": {"message_id": "message-1"},
        }
        unsupported = {
            "@odata.type": "#microsoft.graph.itemAttachment",
            "name": "embedded",
            "contentType": "message/rfc822",
            "contentBytes": "",
        }
        with patch.object(
            request_handler.mail_ops, "get_message_attachments", return_value=[unsupported],
        ):
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_ATTACHMENT")

    def test_rejects_overlong_folder_and_message_identifiers(self):
        listing = {
            **self.request,
            "capability": "messages.list_folder",
            "input": {
                "folder": ["x" * 201],
                "unread_only": False,
                "top": 10,
                "include_flagged": False,
            },
        }
        lookup = {
            **self.request,
            "capability": "messages.get_message",
            "input": {"message_id": "x" * 2049},
        }
        with patch.object(request_handler.mail_ops, "find_folder_messages") as list_messages, \
             patch.object(request_handler.mail_ops, "get_message") as get_message:
            folder_response = request_handler.handle_request(listing, "admin")
            message_response = request_handler.handle_request(lookup, "admin")
        self.assertEqual(folder_response["error"]["code"], "INVALID_INPUT")
        self.assertEqual(message_response["error"]["code"], "INVALID_INPUT")
        list_messages.assert_not_called()
        get_message.assert_not_called()

    def test_moves_message_and_conversation_and_can_skip_missing_folder(self):
        move = {
            **self.request,
            "capability": "messages.move_message",
            "input": {"message_id": "message-1", "destination": "deleteditems"},
        }
        skip = {
            **self.request,
            "capability": "messages.move_message",
            "input": {
                "message_id": "message-1",
                "destination": ["Registration", "Welcome"],
                "skip_if_missing": True,
            },
        }
        move_conversation = {
            **self.request,
            "capability": "messages.move_conversation",
            "input": {
                "conversation_id": "conversation-1",
                "destination": ["Registration", "Payment"],
            },
        }
        with patch.object(request_handler.mail_ops, "move_message",
                          side_effect=["new-id", None]) as move_message, \
             patch.object(request_handler.mail_ops, "move_conversation",
                          return_value=["new-1", "new-2"]) as move_thread:
            moved = request_handler.handle_request(move, "admin")
            skipped = request_handler.handle_request(skip, "admin")
            thread = request_handler.handle_request(move_conversation, "admin")
        self.assertEqual(moved["result"], {"moved": True, "message_id": "new-id"})
        self.assertEqual(skipped["result"], {"moved": False, "message_id": None})
        self.assertEqual(thread["result"], {"message_ids": ["new-1", "new-2"]})
        self.assertTrue(move_message.call_args_list[1].kwargs["skip_if_missing"])
        move_thread.assert_called_once_with(
            "example", "admin", "conversation-1", ["Registration", "Payment"],
        )

    def test_renders_message_pdf_using_only_bounded_message_fields(self):
        request = {
            **self.request,
            "capability": "messages.render_message_pdf",
            "input": {
                "subject": "Refund approved",
                "from_address": "registrar@example.invalid",
                "from_name": "Registrar",
                "received_at": "2026-09-28T12:00:00Z",
                "cc_addresses": ["treasurer@example.invalid"],
                "body": "Approved.",
            },
        }
        with patch.object(
            request_handler.mail_ops, "render_message_pdf", return_value=b"pdf",
        ) as render:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"]["pdf_base64"], "cGRm")
        render.assert_called_once_with(
            SimpleNamespace(
                subject="Refund approved",
                from_address="registrar@example.invalid",
                from_name="Registrar",
                received_at="2026-09-28T12:00:00Z",
                cc_addresses=["treasurer@example.invalid"],
            ),
            "Approved.",
        )

    def test_rejects_unbounded_pdf_input_and_empty_rendered_pdf(self):
        request = {
            **self.request,
            "capability": "messages.render_message_pdf",
            "input": {
                "subject": "Refund approved",
                "from_address": "registrar@example.invalid",
                "body": "Approved.",
                "instance": "other",
            },
        }
        with patch.object(request_handler.mail_ops, "render_message_pdf") as render:
            invalid = request_handler.handle_request(request, "admin")
        self.assertEqual(invalid["error"]["code"], "INVALID_INPUT")
        render.assert_not_called()
        request["input"].pop("instance")
        with patch.object(request_handler.mail_ops, "render_message_pdf", return_value=b""):
            empty = request_handler.handle_request(request, "admin")
        self.assertEqual(empty["error"]["code"], "OUTPUT_TOO_LARGE")


def _rollover_request(capability, input_data, caller="register"):
    return {
        "protocol": "jems.request.v1", "request_id": "request-1",
        "client": "example", "caller": caller, "capability": capability,
        "input": input_data,
    }


class TestFolderAndRuleManagement(unittest.TestCase):
    def test_find_root_folder(self):
        request = _rollover_request("messages.find_root_folder", {"display_name": "Archive"})
        with patch.object(request_handler.mail_ops, "find_root_folder", return_value="archive-1") as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"folder_id": "archive-1"})
        fn.assert_called_once_with("example", "admin", "Archive")

    def test_find_root_folder_only_register_may_call(self):
        request = _rollover_request("messages.find_root_folder", {"display_name": "Archive"}, caller="go")
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_find_root_folder_unsupported_capability(self):
        request = _rollover_request("messages.find_root_folder", {"display_name": "Archive"})
        with patch.object(request_handler.mail_ops, "find_root_folder", side_effect=NotImplementedError()):
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")

    def test_ensure_folder_path(self):
        request = _rollover_request("messages.ensure_folder_path", {
            "root_folder_id": "archive-1", "path_segments": ["Registration", "2026"],
        })
        with patch.object(request_handler.mail_ops, "ensure_folder_path", return_value="year-1") as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"folder_id": "year-1"})
        fn.assert_called_once_with("example", "admin", "archive-1", ["Registration", "2026"])

    def test_ensure_folder_path_rejects_empty_segments(self):
        request = _rollover_request("messages.ensure_folder_path", {
            "root_folder_id": "archive-1", "path_segments": [],
        })
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_list_child_folders(self):
        request = _rollover_request("messages.list_child_folders", {"parent_folder_id": "p1"})
        with patch.object(request_handler.mail_ops, "list_child_folders",
                           return_value=[{"id": "a", "displayName": "Admin"}]) as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"folders": [{"id": "a", "displayName": "Admin"}]})
        fn.assert_called_once_with("example", "admin", "p1")

    def test_move_folder(self):
        request = _rollover_request("messages.move_folder", {"folder_id": "f1", "destination_parent_id": "d1"})
        with patch.object(request_handler.mail_ops, "move_folder") as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"moved": True})
        fn.assert_called_once_with("example", "admin", "f1", "d1")

    def test_rename_folder(self):
        request = _rollover_request("messages.rename_folder", {"folder_id": "f1", "new_name": "2026 Fall"})
        with patch.object(request_handler.mail_ops, "rename_folder") as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"renamed": True})
        fn.assert_called_once_with("example", "admin", "f1", "2026 Fall")

    def test_rename_folder_rejects_a_blank_name(self):
        request = _rollover_request("messages.rename_folder", {"folder_id": "f1", "new_name": "  "})
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_list_inbox_rules(self):
        request = _rollover_request("messages.list_inbox_rules", {})
        with patch.object(request_handler.mail_ops, "list_inbox_rules", return_value=[{"id": "r1"}]) as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"rules": [{"id": "r1"}]})
        fn.assert_called_once_with("example", "admin")

    def test_update_inbox_rule_folders(self):
        request = _rollover_request("messages.update_inbox_rule_folders", {
            "rule_id": "r1", "move_to_folder_id": "new-1",
        })
        with patch.object(request_handler.mail_ops, "update_inbox_rule_folders") as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"updated": True})
        fn.assert_called_once_with("example", "admin", "r1", move_to_folder_id="new-1", copy_to_folder_id=None)

    def test_update_inbox_rule_folders_requires_at_least_one_target(self):
        request = _rollover_request("messages.update_inbox_rule_folders", {"rule_id": "r1"})
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")


class TestTagMessage(unittest.TestCase):
    def test_tags_a_message_for_go(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": ["Family"]}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "tag_message") as fn:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["result"], {"tagged": True})
        fn.assert_called_once_with("example", "personal", "m1", ["Family"])

    def test_tags_a_message_for_register(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": ["Family"]}, caller="register",
        )
        with patch.object(request_handler.mail_ops, "tag_message"):
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], {"tagged": True})

    def test_tags_a_message_for_bookkeeping(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": ["example/Expenses"]}, caller="bookkeeping",
        )
        with patch.object(request_handler.mail_ops, "tag_message") as fn:
            response = request_handler.handle_request(request, "owner-gmail")
        self.assertEqual(response["result"], {"tagged": True})
        fn.assert_called_once_with("example", "owner-gmail", "m1", ["example/Expenses"])

    def test_other_callers_rejected(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": ["Family"]}, caller="photos",
        )
        response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_rejects_too_many_categories(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": [f"c{i}" for i in range(21)]}, caller="go",
        )
        response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_capability_unavailable_surfaces_cleanly(self):
        request = _rollover_request(
            "messages.tag_message", {"message_id": "m1", "categories": ["Family"]}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "tag_message", side_effect=NotImplementedError()):
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")


class TestDeleteMessage(unittest.TestCase):

    def test_deletes_a_message_for_go(self):
        request = _rollover_request(
            "messages.delete_message", {"message_id": "m1"}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "delete_message") as fn:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["result"], {"deleted": True})
        fn.assert_called_once_with("example", "personal", "m1")

    def test_deletes_a_message_for_tasks(self):
        request = _rollover_request(
            "messages.delete_message", {"message_id": "m1"}, caller="tasks",
        )
        with patch.object(request_handler.mail_ops, "delete_message") as fn:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["result"], {"deleted": True})
        fn.assert_called_once_with("example", "personal", "m1")

    def test_other_callers_rejected(self):
        request = _rollover_request(
            "messages.delete_message", {"message_id": "m1"}, caller="register",
        )
        response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_capability_unavailable_surfaces_cleanly(self):
        request = _rollover_request(
            "messages.delete_message", {"message_id": "m1"}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "delete_message", side_effect=NotImplementedError()):
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")


class TestMarkSpam(unittest.TestCase):

    def test_marks_spam_for_go(self):
        request = _rollover_request(
            "messages.mark_spam", {"message_id": "m1"}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "mark_spam") as fn:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["result"], {"marked_spam": True})
        fn.assert_called_once_with("example", "personal", "m1")

    def test_marks_spam_for_tasks(self):
        request = _rollover_request(
            "messages.mark_spam", {"message_id": "m1"}, caller="tasks",
        )
        with patch.object(request_handler.mail_ops, "mark_spam") as fn:
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["result"], {"marked_spam": True})
        fn.assert_called_once_with("example", "personal", "m1")

    def test_other_callers_rejected(self):
        request = _rollover_request(
            "messages.mark_spam", {"message_id": "m1"}, caller="register",
        )
        response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_capability_unavailable_surfaces_cleanly(self):
        request = _rollover_request(
            "messages.mark_spam", {"message_id": "m1"}, caller="go",
        )
        with patch.object(request_handler.mail_ops, "mark_spam", side_effect=NotImplementedError()):
            response = request_handler.handle_request(request, "personal")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")


class TestGetUnsubscribeInfo(unittest.TestCase):
    def test_returns_parsed_info_for_register(self):
        request = _rollover_request(
            "messages.get_unsubscribe_info", {"message_id": "m1"}, caller="register",
        )
        info = {"mailto": None, "url": "https://example.com/u", "one_click": True}
        with patch.object(request_handler.mail_ops, "get_unsubscribe_info", return_value=info) as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], info)
        fn.assert_called_once_with("example", "admin", "m1")

    def test_returns_parsed_info_for_go(self):
        request = _rollover_request(
            "messages.get_unsubscribe_info", {"message_id": "m1"}, caller="go",
        )
        info = {"mailto": None, "url": "https://example.com/u", "one_click": True}
        with patch.object(request_handler.mail_ops, "get_unsubscribe_info", return_value=info) as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], info)
        fn.assert_called_once_with("example", "admin", "m1")

    def test_returns_parsed_info_for_tasks(self):
        request = _rollover_request(
            "messages.get_unsubscribe_info", {"message_id": "m1"}, caller="tasks",
        )
        info = {"mailto": None, "url": "https://example.com/u", "one_click": True}
        with patch.object(request_handler.mail_ops, "get_unsubscribe_info", return_value=info) as fn:
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["result"], info)
        fn.assert_called_once_with("example", "admin", "m1")

    def test_other_callers_rejected(self):
        request = _rollover_request(
            "messages.get_unsubscribe_info", {"message_id": "m1"}, caller="website",
        )
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_missing_message_id_rejected(self):
        request = _rollover_request("messages.get_unsubscribe_info", {}, caller="register")
        response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_capability_unavailable_surfaces_cleanly(self):
        request = _rollover_request(
            "messages.get_unsubscribe_info", {"message_id": "m1"}, caller="register",
        )
        with patch.object(request_handler.mail_ops, "get_unsubscribe_info", side_effect=NotImplementedError()):
            response = request_handler.handle_request(request, "admin")
        self.assertEqual(response["error"]["code"], "CAPABILITY_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
