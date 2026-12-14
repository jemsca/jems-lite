"""Offline tests for notification_templates.py."""

import json
import tempfile
import unittest
from pathlib import Path

from notification_templates import (
    NotificationTemplateError, load_notification_templates, render_notification,
)


def _write_messages_json(root: str, client: str, config: dict) -> None:
    client_dir = Path(root) / client
    client_dir.mkdir(parents=True, exist_ok=True)
    (client_dir / "messages.json").write_text(json.dumps(config), encoding="utf-8")


class TestLoadNotificationTemplates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_returns_empty_dict_when_messages_json_is_missing(self):
        self.assertEqual(load_notification_templates("example", clients_root=self.root), {})

    def test_returns_empty_dict_when_no_templates_configured(self):
        _write_messages_json(self.tmp.name, "example", {"instances": {}})
        self.assertEqual(load_notification_templates("example", clients_root=self.root), {})

    def test_returns_configured_templates(self):
        _write_messages_json(self.tmp.name, "example", {
            "notification_templates": {"payment_confirmation": {"subject": "Hi", "body": "Thanks"}},
        })
        templates = load_notification_templates("example", clients_root=self.root)
        self.assertEqual(templates["payment_confirmation"]["subject"], "Hi")

    def test_rejects_a_non_object_templates_block(self):
        _write_messages_json(self.tmp.name, "example", {"notification_templates": "nope"})
        with self.assertRaises(NotificationTemplateError):
            load_notification_templates("example", clients_root=self.root)


class TestRenderNotification(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _write_messages_json(self.tmp.name, "example", {
            "notification_templates": {
                "payment_confirmation": {
                    "subject": "Payment received - {{session}}",
                    "body": "Hi {{first_name}},\n\nWe received your payment of ${{amount}} for {{session}}.",
                },
            },
        })

    def test_renders_subject_and_body(self):
        subject, body = render_notification(
            "example", "payment_confirmation",
            {"first_name": "Jane", "amount": "45.00", "session": "2026 Fall"},
            clients_root=self.root,
        )
        self.assertEqual(subject, "Payment received - 2026 Fall")
        self.assertIn("Hi Jane,", body)
        self.assertIn("$45.00", body)

    def test_unknown_notification_type_raises(self):
        with self.assertRaises(NotificationTemplateError):
            render_notification("example", "refund_issued", {}, clients_root=self.root)

    def test_missing_merge_value_raises(self):
        with self.assertRaises(NotificationTemplateError):
            render_notification(
                "example", "payment_confirmation", {"first_name": "Jane"}, clients_root=self.root,
            )

    def test_non_scalar_merge_value_raises(self):
        with self.assertRaises(NotificationTemplateError):
            render_notification(
                "example", "payment_confirmation",
                {"first_name": "Jane", "amount": ["45.00"], "session": "2026 Fall"},
                clients_root=self.root,
            )

    def test_numeric_merge_value_is_stringified(self):
        subject, body = render_notification(
            "example", "payment_confirmation",
            {"first_name": "Jane", "amount": 45.0, "session": "2026 Fall"},
            clients_root=self.root,
        )
        self.assertIn("$45.0", body)


if __name__ == "__main__":
    unittest.main()
