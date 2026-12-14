
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import action_loader


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


VALID_ACTION = {
    "name": "create_refund_entry",
    "summary": "Creates a pending refund Payment row from member/amount data",
    "cli_action": "create-refund",
    "params": [{"name": "member", "kind": "literal", "required": True}],
}


class TestActionLoader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.actions_root = Path(self.tmp.name) / "actions"
        self.clients_root = Path(self.tmp.name) / "clients"
        actions_patcher = patch.object(action_loader, "ACTIONS_ROOT", self.actions_root)
        clients_patcher = patch.object(action_loader, "CLIENTS_ROOT", self.clients_root)
        actions_patcher.start()
        clients_patcher.start()
        self.addCleanup(actions_patcher.stop)
        self.addCleanup(clients_patcher.stop)

    # -- load_action_registry / find_action ---------------------------------

    def test_no_manifest_at_all_returns_empty_registry_not_an_error(self):
        registry = action_loader.load_action_registry("bookkeeping")
        self.assertEqual(registry, {"tool": "bookkeeping", "actions": []})

    def test_real_manifest_returns_its_actions(self):
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "actions": [VALID_ACTION]})
        registry = action_loader.load_action_registry("bookkeeping")
        self.assertEqual(registry["actions"], [VALID_ACTION])

    def test_manifest_missing_required_key_raises(self):
        _write_json(self.actions_root / "broken" / "manifest.json", {"tool": "broken"})  # no "actions"
        with self.assertRaises(action_loader.ActionError) as ctx:
            action_loader.load_action_registry("broken")
        self.assertIn("actions", str(ctx.exception))

    def test_find_action_returns_none_when_tool_has_nothing_registered(self):
        self.assertIsNone(action_loader.find_action("bookkeeping", "create_refund_entry"))

    def test_find_action_returns_none_for_unknown_name(self):
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "actions": [VALID_ACTION]})
        self.assertIsNone(action_loader.find_action("bookkeeping", "delete_everything"))

    def test_find_action_returns_the_real_entry(self):
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "actions": [VALID_ACTION]})
        found = action_loader.find_action("bookkeeping", "create_refund_entry")
        self.assertEqual(found, VALID_ACTION)

    # -- is_allowlisted -------------------------------------------------

    def test_no_client_jems_json_at_all_is_not_allowlisted(self):
        self.assertFalse(action_loader.is_allowlisted("example", "bookkeeping", "create_refund_entry"))

    def test_client_jems_json_with_no_vetted_actions_key_is_not_allowlisted(self):
        _write_json(self.clients_root / "example" / "jems.json", {"client": "example", "tools": {}})
        self.assertFalse(action_loader.is_allowlisted("example", "bookkeeping", "create_refund_entry"))

    def test_client_jems_json_allowlisting_a_different_action_is_not_allowlisted(self):
        _write_json(self.clients_root / "example" / "jems.json", {
            "client": "example", "tools": {"bookkeeping": {"vetted_actions": ["some_other_action"]}},
        })
        self.assertFalse(action_loader.is_allowlisted("example", "bookkeeping", "create_refund_entry"))

    def test_client_jems_json_explicitly_allowlisting_the_action_is_allowlisted(self):
        _write_json(self.clients_root / "example" / "jems.json", {
            "client": "example", "tools": {"bookkeeping": {"vetted_actions": ["create_refund_entry"]}},
        })
        self.assertTrue(action_loader.is_allowlisted("example", "bookkeeping", "create_refund_entry"))

    # -- is_ready_to_invoke (both gates) ---------------------------------

    def test_ready_to_invoke_requires_both_gates(self):
        # gate 1 only (tool vets it, client doesn't allow it)
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "actions": [VALID_ACTION]})
        self.assertFalse(action_loader.is_ready_to_invoke("example", "bookkeeping", "create_refund_entry"))

        # gate 2 only (client allows it, tool never vetted it)
        _write_json(self.clients_root / "other-client" / "jems.json", {
            "client": "other-client", "tools": {"bookkeeping": {"vetted_actions": ["create_refund_entry"]}},
        })
        self.assertFalse(action_loader.is_ready_to_invoke("other-client", "accounts", "create_refund_entry"))

        # both gates true
        _write_json(self.clients_root / "example" / "jems.json", {
            "client": "example", "tools": {"bookkeeping": {"vetted_actions": ["create_refund_entry"]}},
        })
        self.assertTrue(action_loader.is_ready_to_invoke("example", "bookkeeping", "create_refund_entry"))


if __name__ == "__main__":
    unittest.main()
