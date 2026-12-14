import unittest
from unittest.mock import patch

import sweep
from shared.message_links import add_message_reference


def _message(**overrides):
    base = {
        "id": "msg-1",
        "conversation_id": "conv-1",
        "web_link": "https://mail.example.com/msg-1",
        "subject": "Hello",
        "from_name": "Someone",
        "from_address": "someone@example.com",
        "to": [], "cc": [], "bcc": [],
        "received_at": "2026-09-25T12:00:00Z",
        "body": "Can you look into this?",
    }
    base.update(overrides)
    if base.get("web_link") and "task_link" not in overrides:
        base["task_link"] = add_message_reference(
            base["web_link"], base["id"], base.get("conversation_id"),
        )
    return base


def _board(**overrides):
    base = dict(
        task_route="go_jems_tasks", task_context="jems", new_item_bucket="Inbox",
        seen_msg_ids=set(), conv_map={}, done_conv_map={},
    )
    base.update(overrides)
    return sweep.BoardState(**base)


def _ctx(**overrides):
    board_overrides = overrides.pop("board", {})
    default_task_route = overrides.get("default_task_route", "go_jems_tasks")
    boards = overrides.pop("boards", None)
    if boards is None:
        boards = {default_task_route: _board(task_route=default_task_route, **board_overrides)}
    base = dict(
        client="jems", messages_instance="personal", hub_route="go_personal_mail",
        default_task_route=default_task_route,
        bucket=None, routing_profile=sweep.DEFAULT_ROUTING_PROFILE,
        tag_rules=[], default_tag=None, boards=boards, commit=False,
    )
    base.update(overrides)
    return sweep.GoContext(**base)


class TestMessageSubjectLine(unittest.TestCase):
    """A clickable provider-native Subject link with reference metadata in its query."""

    def test_new_task_links_the_subject_when_a_web_link_exists(self):
        message = _message(subject="Hello", web_link="https://mail.example.com/msg-1")
        self.assertEqual(
            sweep._message_subject_line(message),
            "[Hello](https://mail.example.com/msg-1?jems_message_id=msg-1&jems_conversation_id=conv-1)",
        )

    def test_reply_subject_link_carries_message_and_conversation_references(self):
        message = _message(
            subject="Hello", web_link="https://mail.example.com/msg-1", conversation_id="conv-1",
        )
        self.assertEqual(
            sweep._message_subject_line(message, reply=True),
            "[Re: Hello](https://mail.example.com/msg-1?jems_message_id=msg-1&jems_conversation_id=conv-1)",
        )

    def test_no_web_link_falls_back_to_plain_text(self):
        message = _message(subject="Hello", web_link="")
        self.assertEqual(sweep._message_subject_line(message), "Hello")
        self.assertEqual(sweep._message_subject_line(message, reply=True), "Re: Hello")

    def test_reply_without_conversation_id_still_has_message_reference(self):
        message = _message(subject="Hello", web_link="https://mail.example.com/msg-1", conversation_id="")
        self.assertEqual(
            sweep._message_subject_line(message, reply=True),
            "[Re: Hello](https://mail.example.com/msg-1?jems_message_id=msg-1)",
        )


class TestProcessMessage(unittest.TestCase):
    def test_already_triaged_message_is_skipped(self):
        ctx = _ctx(board={"seen_msg_ids": {"msg-1"}})
        with patch("sweep.request_hub_capability") as request:
            sweep.process_message(ctx, _message())
            request.assert_not_called()

    def test_reply_on_open_thread_creates_subtask(self):
        ctx = _ctx(board={"conv_map": {"conv-1": "task-root-1"}}, commit=True)
        with patch("sweep.request_hub_capability", return_value={"task_id": "reply-task-1"}) as request:
            sweep.process_message(ctx, _message())
        request.assert_called_once()
        self.assertEqual(request.call_args.args[:3], (
            "jems", "tasks.add_message_task", "go_jems_tasks",
        ))
        input_data = request.call_args.args[3]
        self.assertEqual(input_data["parent"], "task-root-1")
        self.assertEqual(input_data["title"], "New reply received")
        self.assertIn("Re: Hello", input_data["note"])
        self.assertIn("From: Someone", input_data["note"])
        self.assertIn("jems_message_id=msg-1", input_data["note"])
        self.assertIn("jems_conversation_id=conv-1", input_data["note"])

    def test_messages_in_one_batch_group_under_first_created_task(self):
        """A board with a new task is re-read before a later reply uses a
        recorded id: positional ids (markdown) move when a task is inserted."""
        ctx = _ctx(commit=True)
        moved_state = {
            "context": "jems", "new_item_bucket": "Inbox", "status_buckets": {},
            "seen_message_ids": ["msg-1"], "conversations_by_status": {},
            "conversations_by_bucket": {"Inbox": {"conv-1": "parent-task-now-second"}},
        }
        with patch("sweep.request_hub_capability", side_effect=[
            {"task_id": "parent-task"}, moved_state, {"task_id": "reply-task"},
        ]) as request:
            sweep.process_message(ctx, _message(id="msg-1"))
            self.assertEqual(ctx.boards["go_jems_tasks"].conv_map["conv-1"], "parent-task")
            sweep.process_message(ctx, _message(id="msg-2", subject="Second message"))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args_list[0].args[3]["title"], "Someone")
        self.assertNotIn("parent", request.call_args_list[0].args[3])
        self.assertEqual(request.call_args_list[1].args[1], "tasks.get_message_link_state")
        self.assertEqual(request.call_args_list[2].args[3]["parent"], "parent-task-now-second")

    def test_a_reply_subject_gets_no_second_re(self):
        self.assertEqual(sweep._message_subject_line({"subject": "Re: Hello"}, reply=True), "Re: Hello")
        self.assertEqual(sweep._message_subject_line({"subject": "Hello"}, reply=True), "Re: Hello")

    def test_reply_on_open_thread_dry_run_does_not_write(self):
        ctx = _ctx(board={"conv_map": {"conv-1": "task-root-1"}}, commit=False)
        with patch("sweep.request_hub_capability") as request:
            sweep.process_message(ctx, _message())
            request.assert_not_called()

    def test_reply_on_done_thread_resurfaces_and_adds_subtask(self):
        ctx = _ctx(board={"done_conv_map": {"conv-1": "task-root-1"}}, commit=True, bucket="Inbox")
        with patch("sweep.request_hub_capability", side_effect=[
            {"moved": True}, {"task_id": "new-task"},
        ]) as request:
            sweep.process_message(ctx, _message())
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args[:3], (
                "jems", "tasks.resurface_task", "go_jems_tasks",
            ))
            self.assertEqual(request.call_args_list[0].args[3], {
                "task_id": "task-root-1", "bucket": "Inbox",
            })
            self.assertEqual(request.call_args_list[1].args[:3], (
                "jems", "tasks.add_message_task", "go_jems_tasks",
            ))
            self.assertEqual(request.call_args_list[1].args[3]["parent"], "task-root-1")
            self.assertIn("jems_conversation_id=conv-1", request.call_args_list[1].args[3]["note"])

    def test_acknowledge_only_message_is_filed_not_tasked(self):
        ctx = _ctx()
        message = _message(subject="Thanks", body="Thanks so much!")
        with patch("sweep.request_hub_capability") as request:
            sweep.process_message(ctx, message)
            request.assert_not_called()

    def test_acknowledge_fires_even_when_quoting_a_long_prior_message(self):
        """Regression: a real false negative - a short thanks quoting a prior approval wasn't recognized as an acknowledge because the RAW body (quoted history included) was being classified directly, tripping classify_acknowledge()'s own length/"?" guards even though the sender's own new text was just "Thanks!"."""
        ctx = _ctx()
        body = (
            "Thanks!\n\n"
            "On Wed, Oct 1, 2026 at 9:00 AM Taylor Reed <taylor@example.com> wrote:\n"
            "> Approved - go ahead and process it. Let me know if you need "
            "anything else from me on this one?"
        )
        message = _message(subject="Re: Refund approval", body=body)
        with patch("sweep.request_hub_capability") as request:
            sweep.process_message(ctx, message)
            request.assert_not_called()

    def test_unclassified_message_falls_through_to_task(self):
        ctx = _ctx(commit=True)
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1"}) as request:
            sweep.process_message(ctx, _message())
            request.assert_called_once()
            self.assertEqual(request.call_args.args[:3], (
                "jems", "tasks.add_message_task", "go_jems_tasks",
            ))
            self.assertIn("jems_message_id=msg-1", request.call_args.args[3]["note"])
            self.assertIn("jems_conversation_id=conv-1", request.call_args.args[3]["note"])

    def test_unclassified_message_dry_run_does_not_write(self):
        ctx = _ctx(commit=False)
        with patch("sweep.request_hub_capability") as request:
            sweep.process_message(ctx, _message())
            request.assert_not_called()

    def test_task_gets_tag_from_tag_rules(self):
        ctx = _ctx(commit=True, tag_rules=[{"from_domain": "example.com", "tag": "#client"}])
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1", "tagged": True}) as request:
            sweep.process_message(ctx, _message())
            # call_args_list[0] is the task-filing call; a resolved tag also
            # fires handle_mailbox_tag's own messages.tag_message call.
            self.assertEqual(request.call_args_list[0].args[3]["tag"], "#client")

    def test_unwired_destination_still_falls_through_to_task(self):
        profile = {"rules": [{"classifier": "acknowledge", "destination": "memories"}]}
        ctx = _ctx(commit=True, routing_profile=profile)
        message = _message(subject="Thanks", body="Thanks so much!")
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1"}) as request:
            sweep.process_message(ctx, message)
            request.assert_called_once()

    def test_returns_the_default_boards_own_task_route(self):
        ctx = _ctx(commit=True, default_task_route="go_jems_tasks")
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1"}):
            self.assertEqual(sweep.process_message(ctx, _message()), "go_jems_tasks")

    def test_cross_context_tag_rule_routes_to_the_other_board_not_the_default(self):
        """A tag_rule's own `task_route` sends a matching message to a
        DIFFERENT board than the instance's own default - e.g. a business
        contact emailing a predominantly-personal mailbox."""
        other_board = _board(task_route="go_jems_tasks", task_context="jems",
                              seen_msg_ids=set(), conv_map={}, done_conv_map={})
        default_board = _board(task_route="go_personal_tasks", task_context="personal")
        ctx = _ctx(
            commit=True,
            default_task_route="go_personal_tasks",
            boards={"go_personal_tasks": default_board, "go_jems_tasks": other_board},
            tag_rules=[{"from_domain": "example.com", "tag": "#client", "task_route": "go_jems_tasks"}],
        )
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1", "tagged": True}) as request:
            route = sweep.process_message(ctx, _message())
            self.assertEqual(route, "go_jems_tasks")
            self.assertEqual(request.call_args_list[0].args[:3], (
                "jems", "tasks.add_message_task", "go_jems_tasks",
            ))
            self.assertEqual(request.call_args_list[0].args[3]["tag"], "#client")

    def test_cross_context_rule_checks_dedup_against_the_redirected_board(self):
        """A message already triaged on the REDIRECTED board (not the
        instance's own default board) must still be recognized as seen -
        the whole point of loading that board's own state up front."""
        other_board = _board(task_route="go_jems_tasks", seen_msg_ids={"msg-1"})
        default_board = _board(task_route="go_personal_tasks", seen_msg_ids=set())
        ctx = _ctx(
            default_task_route="go_personal_tasks",
            boards={"go_personal_tasks": default_board, "go_jems_tasks": other_board},
            tag_rules=[{"from_domain": "example.com", "tag": "#client", "task_route": "go_jems_tasks"}],
        )
        with patch("sweep.request_hub_capability") as request:
            route = sweep.process_message(ctx, _message())
            self.assertEqual(route, "go_jems_tasks")
            request.assert_not_called()

    def test_rule_with_no_task_route_override_stays_on_the_default_board(self):
        default_board = _board(task_route="go_personal_tasks")
        ctx = _ctx(
            commit=True,
            default_task_route="go_personal_tasks",
            boards={"go_personal_tasks": default_board},
            tag_rules=[{"from_address": "TODO-placeholder", "tag": "#family"}],
        )
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1"}) as request:
            route = sweep.process_message(ctx, _message())
            self.assertEqual(route, "go_personal_tasks")
            self.assertEqual(request.call_args.args[:3], (
                "jems", "tasks.add_message_task", "go_personal_tasks",
            ))


class TestHandleMailboxTag(unittest.TestCase):
    def test_noop_when_no_tag_resolved(self):
        ctx = _ctx(commit=True)
        with patch("sweep.request_hub_capability") as request:
            sweep.handle_mailbox_tag(ctx, _message(), None)
        request.assert_not_called()

    def test_noop_on_dry_run_even_with_a_tag(self):
        ctx = _ctx(commit=False)
        with patch("sweep.request_hub_capability") as request:
            sweep.handle_mailbox_tag(ctx, _message(), "family")
        request.assert_not_called()

    def test_tags_the_message_through_hub_when_committed(self):
        ctx = _ctx(commit=True)
        with patch("sweep.request_hub_capability", return_value={"tagged": True}) as request:
            sweep.handle_mailbox_tag(ctx, _message(), "family")
        request.assert_called_once_with(
            "jems", "messages.tag_message", "go_personal_mail",
            {"message_id": "msg-1", "categories": ["family"]},
        )

    def test_tagging_failure_is_caught_and_skipped(self):
        ctx = _ctx(commit=True)
        with patch("sweep.request_hub_capability", side_effect=sweep.HubRequestError("boom")):
            sweep.handle_mailbox_tag(ctx, _message(), "family")  # does not raise


class TestIsReceiptMessage(unittest.TestCase):
    def test_a_configured_vendor_domain_is_a_receipt(self):
        domains = ["shop.test"]
        self.assertTrue(sweep.is_receipt_message(_message(from_address="orders@shop.test"), domains))
        self.assertTrue(sweep.is_receipt_message(_message(from_address="orders@mail.shop.test"), domains))
        self.assertFalse(sweep.is_receipt_message(_message(from_address="orders@notshop.test"), domains))

    def test_no_vendor_domain_is_built_in(self):
        self.assertFalse(sweep.is_receipt_message(_message(from_address="orders@shop.test", subject="Hello")))

    def test_subject_keyword_is_a_receipt(self):
        self.assertTrue(sweep.is_receipt_message(_message(from_address="x@example.com", subject="Your Order Confirmation")))

    def test_configured_keywords_replace_the_defaults(self):
        message = _message(from_address="x@example.com", subject="Your Order Confirmation")
        self.assertFalse(sweep.is_receipt_message(message, subject_keywords=["paid in full"]))

    def test_unrelated_message_is_not_a_receipt(self):
        self.assertFalse(sweep.is_receipt_message(_message(from_address="friend@example.com", subject="Hello")))


class TestHandleAttachments(unittest.TestCase):
    def test_noop_when_no_routes_configured(self):
        ctx = _ctx(commit=True)
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            sweep.handle_attachments(ctx, board, _message(), None)
        request.assert_not_called()

    def test_noop_on_dry_run_even_with_routes_configured(self):
        ctx = _ctx(commit=False, photos_route="go_photos")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            sweep.handle_attachments(ctx, board, _message(), None)
        request.assert_not_called()

    def test_saves_an_image_attachment_to_photos_and_files_a_task(self):
        ctx = _ctx(commit=True, photos_route="go_photos")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "a.jpg", "content_type": "image/jpeg",
                                  "content_base64": "Yg=="}]},
                {"media_item": {"id": "m1"}, "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(), None)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args_list[0].args[:3],
                          ("jems", "messages.get_message_attachments", "go_personal_mail"))
        self.assertEqual(request.call_args_list[1].args[:3],
                          ("jems", "photos.upload_media_item", "go_photos"))
        self.assertEqual(request.call_args_list[2].args[:3],
                          ("jems", "tasks.add_message_task", "go_jems_tasks"))
        self.assertIn("Photos", request.call_args_list[2].args[3]["note"])

    def test_saves_a_non_image_attachment_to_files(self):
        ctx = _ctx(commit=True, files_route="go_files")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "doc.pdf", "content_type": "application/pdf",
                                  "content_base64": "Yg=="}]},
                {"file_id": "f1", "path": "go-attachments/doc.pdf", "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(), None)
        self.assertEqual(request.call_args_list[1].args[:3],
                          ("jems", "files.upload_file", "go_files"))

    def test_an_image_is_not_also_saved_to_files_when_both_are_configured(self):
        ctx = _ctx(commit=True, photos_route="go_photos", files_route="go_files")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "a.jpg", "content_type": "image/jpeg",
                                  "content_base64": "Yg=="}]},
                {"media_item": {"id": "m1"}, "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(), None)
        capabilities_called = [call.args[1] for call in request.call_args_list]
        self.assertNotIn("files.upload_file", capabilities_called)

    def test_calendar_invite_creates_an_event_not_a_file(self):
        ctx = _ctx(commit=True, files_route="go_files", calendar_route="go_calendar")
        board = _board()
        ics = (b"BEGIN:VEVENT\nSUMMARY:Meeting\nDTSTART:20261001T100000Z\n"
               b"DTEND:20261001T110000Z\nEND:VEVENT\n")
        import base64 as b64
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "invite.ics", "content_type": "text/calendar",
                                  "content_base64": b64.b64encode(ics).decode("ascii")}]},
                {"event": {"id": "e1"}, "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(), None)
        capabilities_called = [call.args[1] for call in request.call_args_list]
        self.assertIn("calendar.create_event", capabilities_called)
        self.assertNotIn("files.upload_file", capabilities_called)
        create_call = request.call_args_list[1]
        self.assertEqual(create_call.args[3]["summary"], "Meeting")

    def test_a_duplicate_save_is_still_noted_on_the_task(self):
        ctx = _ctx(commit=True, photos_route="go_photos")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "a.jpg", "content_type": "image/jpeg",
                                  "content_base64": "Yg=="}]},
                {"media_item": {"id": "m1"}, "duplicate": True},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(), None)
        self.assertIn("already saved", request.call_args_list[2].args[3]["note"])

    def test_receipt_attachment_saves_to_the_vault_not_generic_files(self):
        ctx = _ctx(commit=True, files_route="go_files", receipts_route="go_tax_records", receipts_folder="business/2026",
                   receipt_sender_domains=["shop.test"])
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "receipt.pdf", "content_type": "application/pdf",
                                  "content_base64": "Yg=="}]},
                {"file_id": "f1", "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(from_address="orders@shop.test"), None)
        self.assertEqual(request.call_args_list[1].args[:3],
                          ("jems", "files.upload_file", "go_tax_records"))
        self.assertEqual(request.call_args_list[1].args[3]["folder"], "business/2026")
        self.assertIn("Vault", request.call_args_list[2].args[3]["note"])

    def test_non_receipt_attachment_still_uses_generic_files_route(self):
        ctx = _ctx(commit=True, files_route="go_files", receipts_route="go_tax_records")
        board = _board()
        with patch("sweep.request_hub_capability") as request:
            request.side_effect = [
                {"attachments": [{"name": "doc.pdf", "content_type": "application/pdf",
                                  "content_base64": "Yg=="}]},
                {"file_id": "f1", "duplicate": False},
                {"task_id": "task-1"},
            ]
            sweep.handle_attachments(ctx, board, _message(from_address="someone@example.com"), None)
        self.assertEqual(request.call_args_list[1].args[:3],
                          ("jems", "files.upload_file", "go_files"))

    def test_attachment_lookup_failure_is_caught_and_skipped(self):
        ctx = _ctx(commit=True, photos_route="go_photos")
        board = _board()
        with patch("sweep.request_hub_capability", side_effect=sweep.HubRequestError("boom")) as request:
            sweep.handle_attachments(ctx, board, _message(), None)
        request.assert_called_once()

    def test_no_attachments_files_no_task(self):
        ctx = _ctx(commit=True, photos_route="go_photos")
        board = _board()
        with patch("sweep.request_hub_capability", return_value={"attachments": []}) as request:
            sweep.handle_attachments(ctx, board, _message(), None)
        request.assert_called_once()


class TestContactsLabelFallback(unittest.TestCase):
    def test_label_lookup_is_skipped_when_a_tag_rule_already_matched(self):
        ctx = _ctx(
            commit=True,
            contacts_route="go_contacts",
            tag_rules=[{"from_domain": "example.com", "tag": "#client"}],
        )
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1", "tagged": True}) as request:
            sweep.process_message(ctx, _message())
            # Task-filing + mailbox-tagging calls only, never a
            # contacts.find_labels_for_email call.
            self.assertEqual(request.call_count, 2)
            self.assertEqual(
                {c.args[1] for c in request.call_args_list},
                {"tasks.add_message_task", "messages.tag_message"},
            )

    def test_label_lookup_resolves_tag_when_no_tag_rule_matches(self):
        ctx = _ctx(
            commit=True,
            contacts_route="go_contacts",
            label_rules=[{"label": "Family", "tag": "#family"}],
        )
        with patch("sweep.request_hub_capability", side_effect=[
            {"labels": ["Family"]}, {"task_id": "task-1"}, {"tagged": True},
        ]) as request:
            sweep.process_message(ctx, _message())
            self.assertEqual(request.call_args_list[0].args[:3], (
                "jems", "contacts.find_labels_for_email", "go_contacts",
            ))
            self.assertEqual(request.call_args_list[0].args[3], {"email": "someone@example.com"})
            self.assertEqual(request.call_args_list[1].args[3]["tag"], "#family")
            self.assertEqual(request.call_args_list[2].args[1], "messages.tag_message")

    def test_label_rules_route_override_sends_to_the_other_board(self):
        other_board = _board(task_route="go_personal_tasks", task_context="personal")
        default_board = _board(task_route="go_jems_tasks", task_context="jems")
        ctx = _ctx(
            commit=True,
            contacts_route="go_contacts",
            default_task_route="go_jems_tasks",
            boards={"go_jems_tasks": default_board, "go_personal_tasks": other_board},
            label_rules=[{"label": "Family", "tag": "#family", "task_route": "go_personal_tasks"}],
        )
        with patch("sweep.request_hub_capability", side_effect=[
            {"labels": ["Family"]}, {"task_id": "task-1"}, {"tagged": True},
        ]) as request:
            route = sweep.process_message(ctx, _message())
            self.assertEqual(route, "go_personal_tasks")
            self.assertEqual(request.call_args_list[1].args[:3], (
                "jems", "tasks.add_message_task", "go_personal_tasks",
            ))

    def test_no_matching_label_falls_through_to_default_tag(self):
        ctx = _ctx(
            commit=True,
            contacts_route="go_contacts",
            default_tag="#misc",
            label_rules=[{"label": "Family", "tag": "#family"}],
        )
        with patch("sweep.request_hub_capability", side_effect=[
            {"labels": ["Services"]}, {"task_id": "task-1"}, {"tagged": True},
        ]) as request:
            sweep.process_message(ctx, _message())
            self.assertEqual(request.call_args_list[1].args[3]["tag"], "#misc")

    def test_no_contacts_route_configured_skips_lookup_entirely(self):
        ctx = _ctx(commit=True, contacts_route=None, label_rules=[{"label": "Family", "tag": "#family"}])
        with patch("sweep.request_hub_capability", return_value={"task_id": "task-1"}) as request:
            sweep.process_message(ctx, _message())
            self.assertEqual(request.call_count, 1)
            self.assertIsNone(request.call_args.args[3].get("tag"))

    def test_a_failed_label_lookup_fails_open_not_fatal(self):
        ctx = _ctx(commit=True, contacts_route="go_contacts",
                   label_rules=[{"label": "Family", "tag": "#family"}])
        with patch("sweep.request_hub_capability", side_effect=[
            sweep.HubRequestError("boom"), {"task_id": "task-1"},
        ]) as request:
            sweep.process_message(ctx, _message())
            self.assertEqual(request.call_args_list[1].args[3].get("tag"), None)

    def test_label_lookup_is_cached_within_one_sweep(self):
        ctx = _ctx(contacts_route="go_contacts", label_rules=[{"label": "Family", "tag": "#family"}])
        with patch("sweep.request_hub_capability", return_value={"labels": ["Family"]}) as request:
            ctx.labels_for("someone@example.com")
            ctx.labels_for("someone@example.com")
            self.assertEqual(request.call_count, 1)


class TestBuildContext(unittest.TestCase):
    def test_wires_open_and_done_bucket_maps(self):
        instance_cfg = {
            "task_context": "jems", "hub_route": "go_personal_mail", "task_route": "go_jems_tasks",
            "tag_rules": [], "default_tag": None,
        }
        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep._load_go_config", return_value={}), \
             patch("sweep.request_hub_capability", return_value={
                 "context": "jems",
                 "new_item_bucket": "Inbox",
                 "status_buckets": {"doing": "Doing", "waiting": "Waiting", "done": "Done"},
                 "seen_message_ids": ["already-seen"],
                 "conversations_by_status": {
                     "doing": {"open": "t1"},
                     "waiting": {},
                     "done": {"done": "t2"},
                 },
                 "conversations_by_bucket": {"Doing": {"open": "t1"}, "Done": {"done": "t2"}},
             }) as request:

            ctx = sweep.build_context("jems", "personal")
            board = ctx.board_for(None)

            self.assertEqual(ctx.default_task_route, "go_jems_tasks")
            self.assertEqual(ctx.hub_route, "go_personal_mail")
            self.assertEqual(board.task_context, "jems")
            self.assertEqual(board.task_route, "go_jems_tasks")
            self.assertEqual(board.seen_msg_ids, {"already-seen"})
            self.assertEqual(board.conv_map, {"open": "t1"})
            self.assertEqual(board.done_conv_map, {"done": "t2"})
            self.assertEqual(board.new_item_bucket, "Inbox")
            request.assert_called_once_with(
                "jems", "tasks.get_message_link_state", "go_jems_tasks", {},
            )

    def test_missing_task_context_is_a_clear_error(self):
        with patch("sweep._instance_config", return_value={}):
            with self.assertRaises(SystemExit):
                sweep.build_context("jems", "personal")

    def test_task_route_must_resolve_to_the_configured_context(self):
        instance_cfg = {
            "task_context": "jems",
            "hub_route": "go_personal_mail",
            "task_route": "go_jems_tasks",
        }
        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep._load_go_config", return_value={}), \
             patch("sweep.request_hub_capability", return_value={
                 "context": "personal",
                 "new_item_bucket": "Inbox",
                 "status_buckets": {},
                 "seen_message_ids": [],
                 "conversations_by_status": {},
                 "conversations_by_bucket": {},
             }):
            with self.assertRaisesRegex(sweep.HubRequestError, "invalid result"):
                sweep.build_context("jems", "personal")

    def test_a_tag_rules_task_route_override_loads_a_second_board(self):
        instance_cfg = {
            "task_context": "personal", "hub_route": "go_personal_mail",
            "task_route": "go_personal_tasks",
            "tag_rules": [{"from_domain": "example.com", "tag": "#client", "task_route": "go_jems_tasks"}],
        }
        default_state = {
            "context": "personal", "new_item_bucket": "Inbox", "status_buckets": {},
            "seen_message_ids": [], "conversations_by_status": {}, "conversations_by_bucket": {},
        }
        other_state = {
            "context": "jems", "new_item_bucket": "Doing", "status_buckets": {},
            "seen_message_ids": ["other-seen"], "conversations_by_status": {}, "conversations_by_bucket": {},
        }
        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep._load_go_config", return_value={}), \
             patch("sweep.request_hub_capability", side_effect=[default_state, other_state]) as request:
            ctx = sweep.build_context("jems", "personal")

            self.assertEqual(set(ctx.boards), {"go_personal_tasks", "go_jems_tasks"})
            self.assertEqual(ctx.boards["go_jems_tasks"].task_context, "jems")
            self.assertEqual(ctx.boards["go_jems_tasks"].seen_msg_ids, {"other-seen"})
            self.assertEqual(request.call_args_list[1].args[:3], (
                "jems", "tasks.get_message_link_state", "go_jems_tasks",
            ))

    def test_a_second_board_is_only_loaded_once_even_with_multiple_rules_pointing_at_it(self):
        instance_cfg = {
            "task_context": "personal", "hub_route": "go_personal_mail",
            "task_route": "go_personal_tasks",
            "tag_rules": [
                {"from_domain": "a.com", "tag": "#a", "task_route": "go_jems_tasks"},
                {"from_domain": "b.com", "tag": "#b", "task_route": "go_jems_tasks"},
            ],
        }
        state = {
            "context": "jems", "new_item_bucket": None, "status_buckets": {},
            "seen_message_ids": [], "conversations_by_status": {}, "conversations_by_bucket": {},
        }
        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep._load_go_config", return_value={}), \
             patch("sweep.request_hub_capability", side_effect=[
                 {**state, "context": "personal"}, state,
             ]) as request:
            sweep.build_context("jems", "personal")
            self.assertEqual(request.call_count, 2)


class TestProcessInstance(unittest.TestCase):
    def test_sweeps_every_message_and_marks_read_on_commit(self):
        messages = [_message(id="a", conversation_id=None), _message(id="b", conversation_id=None)]
        instance_cfg = {
            "task_context": "jems", "hub_route": "go_personal_mail", "task_route": "go_jems_tasks",
            "folder": ["INBOX"], "tag_rules": [],
        }

        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep.build_context") as build_context, \
             patch("sweep.request_hub_capability") as hub_request, \
             patch("sweep.process_message") as process_message:
            build_context.return_value = _ctx(commit=True)
            process_message.return_value = "go_jems_tasks"
            hub_request.side_effect = [
                {"messages": messages},
                {"marked_count": 2},
            ]

            sweep.process_instance("jems", "personal", commit=True)

            self.assertEqual(process_message.call_count, 2)
            self.assertEqual(hub_request.call_count, 2)
            self.assertEqual(hub_request.call_args_list[0].args[:3], (
                "jems", "messages.sweep_messages", "go_personal_mail",
            ))
            self.assertEqual(hub_request.call_args_list[1].args[:3], (
                "jems", "messages.mark_read", "go_personal_mail",
            ))

    def test_limit_is_passed_through_to_sweep_messages_as_top(self):
        instance_cfg = {
            "task_context": "jems", "hub_route": "go_personal_mail", "task_route": "go_jems_tasks",
            "folder": ["INBOX"], "tag_rules": [],
        }
        with patch("sweep._instance_config", return_value=instance_cfg), \
             patch("sweep.build_context") as build_context, \
             patch("sweep.request_hub_capability") as hub_request, \
             patch("sweep.process_message"):
            build_context.return_value = _ctx(commit=False)
            hub_request.return_value = {"messages": []}

            sweep.process_instance("jems", "personal", limit=5)

            hub_request.assert_called_once_with(
                "jems", "messages.sweep_messages", "go_personal_mail",
                {"folder": ["INBOX"], "unread_only": False, "top": 5},
                timeout=330,
            )


class TestAllTaskRoutes(unittest.TestCase):
    def test_collects_each_instances_default_route(self):
        go_config = {"instances": {
            "personal": {"task_route": "go_personal_tasks"},
            "work": {"task_route": "go_work_tasks"},
        }}
        with patch("sweep._load_go_config", return_value=go_config):
            self.assertEqual(
                sweep._all_task_routes("jems"), ["go_personal_tasks", "go_work_tasks"],
            )

    def test_includes_tag_rule_and_label_rule_overrides_deduplicated(self):
        go_config = {
            "instances": {
                "personal": {
                    "task_route": "go_personal_tasks",
                    "tag_rules": [{"task_route": "go_work_tasks"}, {"task_route": "go_work_tasks"}],
                },
            },
            "label_rules": [{"task_route": "go_personal_tasks"}, {"task_route": "go_jems_tasks"}],
        }
        with patch("sweep._load_go_config", return_value=go_config):
            self.assertEqual(
                sweep._all_task_routes("jems"),
                ["go_personal_tasks", "go_work_tasks", "go_jems_tasks"],
            )

    def test_no_instances_configured_returns_empty(self):
        with patch("sweep._load_go_config", return_value={"instances": {}}):
            self.assertEqual(sweep._all_task_routes("jems"), [])


class TestSweepTaskBoards(unittest.TestCase):
    def test_sweeps_every_route_through_the_hub(self):
        with patch("sweep.request_hub_capability", return_value={
            "sweep": {"moved": {"doing": 0}}, "output": "", "completed_tasks": [],
        }) as request:
            sweep.sweep_task_boards("jems", ["go_personal_tasks", "go_work_tasks"], commit=True)
        self.assertEqual(request.call_count, 2)
        request.assert_any_call(
            "jems", "tasks.sweep_context", "go_personal_tasks", {"commit": True}, timeout=240,
        )
        request.assert_any_call(
            "jems", "tasks.sweep_context", "go_work_tasks", {"commit": True}, timeout=240,
        )

    def test_dry_run_passes_commit_false(self):
        with patch("sweep.request_hub_capability", return_value={
            "sweep": {}, "output": "", "completed_tasks": [],
        }) as request:
            sweep.sweep_task_boards("jems", ["go_personal_tasks"], commit=False)
        request.assert_called_once_with(
            "jems", "tasks.sweep_context", "go_personal_tasks", {"commit": False}, timeout=240,
        )

    def test_one_boards_failure_does_not_stop_the_rest(self):
        with patch("sweep.request_hub_capability", side_effect=[
            sweep.HubRequestError("boom"), {"sweep": {}, "output": "", "completed_tasks": []},
        ]) as request:
            sweep.sweep_task_boards("jems", ["go_personal_tasks", "go_work_tasks"], commit=True)
        self.assertEqual(request.call_count, 2)

    def test_no_routes_does_nothing(self):
        with patch("sweep.request_hub_capability") as request:
            sweep.sweep_task_boards("jems", [], commit=True)
        request.assert_not_called()


class TestSweepDoneEmailArchive(unittest.TestCase):
    GO_CONFIG = {
        "instances": {
            "personal": {
                "hub_route": "go_personal_mail",
                "message_id_pattern": "[A-Za-z0-9_-]+",
            },
            "work": {
                "hub_route": "go_work_mail",
                "message_id_pattern": ".+::[0-9]+",
            },
        },
    }
    MESSAGES = {
        "personal": {"archive_folder": "archive"},
        "work": {"archive_folder": "INBOX.Archive"},
    }

    def _tree(self, note):
        return {"buckets": [{
            "bucket_id": "done-id",
            "nodes": [{
                "id": "task-1", "parent_id": "done-id", "content": "Completed",
                "note": note, "checked": False, "checkbox": False,
            }],
        }]}

    def test_moves_all_linked_messages_and_marks_task_after_success(self):
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}},
                 self._tree("A [msg:abc123] and [msg:INBOX::123]"),
                 {"moved": True, "message_id": "abc123"},
                 {"moved": True, "message_id": "INBOX::123"},
                 {"updated": True},
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=True)
        request.assert_any_call(
            "jems", "messages.move_message", "go_personal_mail",
            {"message_id": "abc123", "destination": "archive"},
        )
        request.assert_any_call(
            "jems", "messages.move_message", "go_work_mail",
            {"message_id": "INBOX::123", "destination": "INBOX.Archive"},
        )
        self.assertEqual(request.call_args_list[-1].args[1], "tasks.update_node")
        self.assertEqual(
            request.call_args_list[-1].args[3],
            {"node_id": "task-1", "append_note": "[go-archived:abc123]\n[go-archived:INBOX::123]"},
        )

    def test_dry_run_does_not_move_messages_or_mark_task(self):
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}},
                 self._tree("A [msg:abc123]"),
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=False)
        self.assertEqual(request.call_count, 2)

    def test_does_not_mark_task_when_a_message_move_fails(self):
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}},
                 self._tree("A [msg:abc123]"),
                 sweep.HubRequestError("mailbox unavailable"),
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=True)
        self.assertFalse(any(call.args[1] == "tasks.update_node" for call in request.call_args_list))

    def test_skips_tasks_already_marked_archived(self):
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}},
                 self._tree("A [msg:abc123] [go-archived:abc123]"),
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=True)
        self.assertEqual(request.call_count, 2)

    def test_archives_newly_linked_mail_on_a_previously_archived_task(self):
        tree = {"buckets": [{
            "bucket_id": "done-id",
            "nodes": [
                {"id": "task-1", "parent_id": "done-id", "content": "Completed",
                 "note": "[msg:abc123] [go-archived:abc123]", "checked": False, "checkbox": False},
                {"id": "step-1", "parent_id": "task-1", "content": "New reply",
                 "note": "[msg:other123]", "checked": False, "checkbox": True},
            ],
        }]}
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}}, tree,
                 {"moved": True, "message_id": "other123"}, {"updated": True},
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=True)
        moves = [call for call in request.call_args_list if call.args[1] == "messages.move_message"]
        self.assertEqual([call.args[3]["message_id"] for call in moves], ["other123"])

    def test_archives_done_task_inside_archive_folders_with_linked_subtask_messages(self):
        tree = {"buckets": [{
            "bucket_id": "done-id",
            "nodes": [
                {"id": "year", "parent_id": "done-id", "content": "2026",
                 "note": "", "checked": False, "checkbox": False},
                {"id": "task-1", "parent_id": "year", "content": "Completed",
                 "note": "[msg:abc123]", "checked": False, "checkbox": False},
                {"id": "step-1", "parent_id": "task-1", "content": "A step",
                 "note": "[msg:other123]", "checked": True, "checkbox": True},
            ],
        }]}
        with patch("sweep._load_go_config", return_value=self.GO_CONFIG), \
             patch("sweep._load_messages_instances", return_value=self.MESSAGES), \
             patch("sweep.request_hub_capability", side_effect=[
                 {"status_buckets": {"done": "Done"}}, tree,
                 {"moved": True, "message_id": "abc123"},
                 {"moved": True, "message_id": "other123"}, {"updated": True},
             ]) as request:
            sweep.sweep_done_email_archive("jems", ["go_work_tasks"], commit=True)
        moves = [call for call in request.call_args_list if call.args[1] == "messages.move_message"]
        self.assertEqual(
            [call.args[3]["message_id"] for call in moves],
            ["abc123", "other123"],
        )


class TestSweepAllInstances(unittest.TestCase):
    def test_sweeps_every_configured_instance(self):
        go_config = {"instances": {"personal": {}, "work": {}}}
        with patch("sweep._load_go_config", return_value=go_config), \
             patch("sweep.process_instance") as process_instance:
            sweep.sweep_all_instances("jems", commit=True, limit=5)

        self.assertEqual(process_instance.call_count, 2)
        process_instance.assert_any_call("jems", "personal", unread_only=None, commit=True, limit=5)
        process_instance.assert_any_call("jems", "work", unread_only=None, commit=True, limit=5)

    def test_one_instances_failure_does_not_stop_the_rest(self):
        go_config = {"instances": {"broken": {}, "personal": {}}}
        with patch("sweep._load_go_config", return_value=go_config), \
             patch("sweep.process_instance") as process_instance:
            process_instance.side_effect = [SystemExit("bad config"), None]
            sweep.sweep_all_instances("jems")

        self.assertEqual(process_instance.call_count, 2)

    def test_no_instances_configured_prints_and_does_not_raise(self):
        with patch("sweep._load_go_config", return_value={"instances": {}}), \
             patch("sweep.process_instance") as process_instance:
            sweep.sweep_all_instances("jems")

        process_instance.assert_not_called()


if __name__ == "__main__":
    unittest.main()
