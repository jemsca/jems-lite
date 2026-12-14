"""Offline tests for the local `.eml` mailbox provider and its wiring into
mail_ops. Every mailbox is a temporary folder with invented messages."""

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import mail_ops

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers", "local"))
from local_mail_client import STATE_FILE, LocalMailClient, LocalMailError  # noqa: E402


def _eml(subject, sender="Pat Example <pat@example.com>", body="Hello there.", date="Mon, 07 Dec 2026 10:00:00 -0500",
         message_id=None, references=None, attachment=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "ops@example.com"
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id or f"<{subject.replace(' ', '-').lower()}@example.com>"
    if references:
        msg["References"] = references
    msg.set_content(body)
    if attachment:
        name, content, content_type = attachment
        maintype, _, subtype = content_type.partition("/")
        msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=name)
    return bytes(msg)


class LocalMailboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "Inbox").mkdir()
        (self.root / "Receipts").mkdir()
        (self.root / "Inbox" / "0001-welcome.eml").write_bytes(
            _eml("Welcome", date="Mon, 07 Dec 2026 10:00:00 -0500"))
        (self.root / "Inbox" / "0002-receipt.eml").write_bytes(_eml(
            "Your receipt", sender="Shop <orders@example.com>", date="Tue, 08 Dec 2026 09:00:00 -0500",
            attachment=("receipt.pdf", b"%PDF-1.4 invented", "application/pdf")))
        (self.root / "Inbox" / "0003-reply.eml").write_bytes(_eml(
            "Re: Welcome", date="Wed, 09 Dec 2026 09:00:00 -0500",
            references="<welcome@example.com>"))
        self.mail = LocalMailClient(str(self.root))

    def test_lists_a_folder_oldest_first_with_metadata(self):
        messages = self.mail.list_messages("inbox", unread_only=False)
        self.assertEqual([m.subject for m in messages], ["Welcome", "Your receipt", "Re: Welcome"])
        first = messages[0]
        self.assertEqual(first.id, "Inbox/0001-welcome.eml")
        self.assertEqual(first.from_address, "pat@example.com")
        self.assertEqual(first.from_name, "Pat Example")
        self.assertEqual(first.to_addresses, ["ops@example.com"])
        self.assertEqual(first.received_at, "2026-12-07T15:00:00+00:00")
        self.assertTrue(first.web_link.startswith("file:"))

    def test_a_reply_shares_its_threads_conversation_id(self):
        by_subject = {m.subject: m for m in self.mail.list_messages("inbox", unread_only=False)}
        self.assertEqual(by_subject["Re: Welcome"].conversation_id, by_subject["Welcome"].conversation_id)

    def test_finds_folders_case_insensitively_and_none_when_missing(self):
        self.assertEqual(self.mail.find_folder_id(["receipts"]), "Receipts")
        self.assertIsNone(self.mail.find_folder_id(["Nope"]))
        self.assertEqual(self.mail.list_messages("Nope"), [])

    def test_mark_read_hides_it_from_an_unread_listing(self):
        self.mail.mark_as_read("Inbox/0001-welcome.eml")
        unread = self.mail.list_messages("inbox", unread_only=True)
        self.assertNotIn("Inbox/0001-welcome.eml", [m.id for m in unread])
        self.assertTrue(self.mail.get_message("Inbox/0001-welcome.eml").is_read)

    def test_body_and_attachments(self):
        self.assertEqual(self.mail.get_message_body_text("Inbox/0001-welcome.eml").strip(), "Hello there.")
        attachments = self.mail.get_message_attachments("Inbox/0002-receipt.eml")
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["name"], "receipt.pdf")
        self.assertEqual(attachments[0]["content_type"], "application/pdf")
        self.assertEqual(base64.b64decode(attachments[0]["content_base64"]), b"%PDF-1.4 invented")
        self.assertEqual(self.mail.get_message_attachments("Inbox/0001-welcome.eml"), [])

    def test_tags_are_additive_and_kept_in_the_state_file(self):
        self.mail.tag_message("Inbox/0001-welcome.eml", ["Friends"])
        self.mail.tag_message("Inbox/0001-welcome.eml", ["Friends", "Family"])
        self.assertEqual(self.mail.get_message("Inbox/0001-welcome.eml").categories, ["Friends", "Family"])
        state = json.loads((self.root / STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(state["tags"]["Inbox/0001-welcome.eml"], ["Friends", "Family"])

    def test_move_returns_the_new_id_and_carries_read_and_tags(self):
        self.mail.mark_as_read("Inbox/0002-receipt.eml")
        self.mail.tag_message("Inbox/0002-receipt.eml", ["Receipts"])
        new_id = self.mail.move_message("Inbox/0002-receipt.eml", "Receipts")
        self.assertEqual(new_id, "Receipts/0002-receipt.eml")
        self.assertFalse((self.root / "Inbox" / "0002-receipt.eml").exists())
        moved = self.mail.get_message(new_id)
        self.assertTrue(moved.is_read)
        self.assertEqual(moved.categories, ["Receipts"])

    def test_move_to_a_missing_folder_fails_except_archive(self):
        with self.assertRaises(LocalMailError):
            self.mail.move_message("Inbox/0001-welcome.eml", "Nope")
        self.assertEqual(self.mail.move_message("Inbox/0001-welcome.eml", "archive"), "Archive/0001-welcome.eml")

    def test_delete_moves_to_trash(self):
        self.mail.delete_message("Inbox/0003-reply.eml")
        self.assertTrue((self.root / "Trash" / "0003-reply.eml").exists())

    def test_ids_cannot_leave_the_mailbox(self):
        for bad in ("../outside.eml", "Inbox\\0001-welcome.eml", "", "Inbox/missing.eml"):
            with self.assertRaises(LocalMailError):
                self.mail.get_message(bad)

    def test_create_draft_writes_an_eml_into_drafts(self):
        message_id = self.mail.create_draft(["pat@example.com"], "Hi", "Draft body")
        drafts = list((self.root / "Drafts").glob("*.eml"))
        self.assertEqual(len(drafts), 1)
        self.assertIn(message_id, drafts[0].read_text(encoding="utf-8"))


class MailOpsLocalWiringTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clients_root = tmp.name
        patcher = patch.object(mail_ops, "CLIENTS_ROOT", self.clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        client_dir = Path(self.clients_root) / "example"
        inbox = client_dir / "data" / "messages" / "home" / "Inbox"
        inbox.mkdir(parents=True)
        (inbox / "0001-hello.eml").write_bytes(_eml(
            "Hello", body="New text.\n\nOn Mon, Pat wrote:\n> old text"))

    def _jems_json(self, instance_cfg):
        path = Path(self.clients_root) / "example" / "jems.json"
        path.write_text(json.dumps({"client": "example", "tools": {"messages": {"instances": {"home": instance_cfg}}}}),
                        encoding="utf-8")

    def test_sweep_messages_reads_the_default_local_mailbox(self):
        self._jems_json({"connector": "local"})
        swept = mail_ops.sweep_messages("example", "home", [])
        self.assertEqual(len(swept), 1)
        self.assertEqual(swept[0]["id"], "Inbox/0001-hello.eml")
        self.assertEqual(swept[0]["subject"], "Hello")
        self.assertEqual(swept[0]["body"], "New text.")
        self.assertTrue(swept[0]["task_link"])

    def test_a_root_outside_the_client_folder_is_refused(self):
        for root in ("../other", os.path.abspath(self.clients_root)):
            self._jems_json({"connector": "local", "root": root})
            with self.assertRaises(ValueError):
                mail_ops._client_for("example", "home")

    def test_importing_mail_ops_does_not_load_unused_providers(self):
        # A fresh interpreter: other tests in this process may have loaded them.
        here = os.path.dirname(os.path.abspath(__file__))
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys, mail_ops; print(sorted(m for m in ('outlook_client', 'gmail_client', "
             "'imap_client', 'zoho_client', 'local_mail_client', 'reportlab') if m in sys.modules))"],
            cwd=here, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
