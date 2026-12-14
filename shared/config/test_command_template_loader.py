
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import command_template_loader


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


VALID_TEMPLATE = {
    "name": "migrate-example",
    "templates": {"python-powershell": "python C:/dev/example/Migration/migrate_to_jems.py"},
}

TEMPLATE_WITH_FLAGS = {
    "name": "create-refund-entry",
    "templates": {
        "python-powershell": "python bookkeeping/cli.py create-refund --amount {amount} --member-id {member_id}",
    },
}


class TestCommandTemplateLoader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.actions_root = Path(self.tmp.name) / "actions"
        patcher = patch.object(command_template_loader, "ACTIONS_ROOT", self.actions_root)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- load_command_template_registry / find_command_template -------------

    def test_no_manifest_at_all_returns_empty_registry_not_an_error(self):
        registry = command_template_loader.load_command_template_registry("tasks")
        self.assertEqual(registry, {"tool": "tasks", "command_templates": []})

    def test_manifest_with_no_command_templates_key_returns_empty_list(self):
        """A tool that only publishes `actions` (no command_templates at
        all) is normal - the two keys are independent."""
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "actions": []})
        registry = command_template_loader.load_command_template_registry("bookkeeping")
        self.assertEqual(registry["command_templates"], [])

    def test_real_manifest_returns_its_command_templates(self):
        _write_json(self.actions_root / "tasks" / "manifest.json",
                    {"tool": "tasks", "command_templates": [VALID_TEMPLATE]})
        registry = command_template_loader.load_command_template_registry("tasks")
        self.assertEqual(registry["command_templates"], [VALID_TEMPLATE])

    def test_manifest_missing_tool_key_raises(self):
        _write_json(self.actions_root / "broken" / "manifest.json", {"command_templates": []})
        with self.assertRaises(command_template_loader.CommandTemplateError) as ctx:
            command_template_loader.load_command_template_registry("broken")
        self.assertIn("tool", str(ctx.exception))

    def test_find_command_template_returns_none_when_nothing_published(self):
        self.assertIsNone(command_template_loader.find_command_template("tasks", "migrate-example"))

    def test_find_command_template_returns_none_for_unknown_name(self):
        _write_json(self.actions_root / "tasks" / "manifest.json",
                    {"tool": "tasks", "command_templates": [VALID_TEMPLATE]})
        self.assertIsNone(command_template_loader.find_command_template("tasks", "delete-everything"))

    def test_find_command_template_returns_the_real_entry(self):
        _write_json(self.actions_root / "tasks" / "manifest.json",
                    {"tool": "tasks", "command_templates": [VALID_TEMPLATE]})
        found = command_template_loader.find_command_template("tasks", "migrate-example")
        self.assertEqual(found, VALID_TEMPLATE)

    # -- render_command_template ------------------------------------------

    def test_render_returns_none_when_nothing_published(self):
        rendered = command_template_loader.render_command_template("tasks", "migrate-example", "python-powershell", {})
        self.assertIsNone(rendered)

    def test_render_returns_none_for_unknown_platform(self):
        _write_json(self.actions_root / "tasks" / "manifest.json",
                    {"tool": "tasks", "command_templates": [VALID_TEMPLATE]})
        rendered = command_template_loader.render_command_template("tasks", "migrate-example", "node-mobile", {})
        self.assertIsNone(rendered)

    def test_render_substitutes_flags(self):
        _write_json(self.actions_root / "bookkeeping" / "manifest.json",
                    {"tool": "bookkeeping", "command_templates": [TEMPLATE_WITH_FLAGS]})
        rendered = command_template_loader.render_command_template(
            "bookkeeping", "create-refund-entry", "python-powershell",
            {"amount": "45.00", "member_id": "1234"},
        )
        self.assertEqual(rendered, "python bookkeeping/cli.py create-refund --amount 45.00 --member-id 1234")

    def test_render_no_flags_needed(self):
        _write_json(self.actions_root / "tasks" / "manifest.json",
                    {"tool": "tasks", "command_templates": [VALID_TEMPLATE]})
        rendered = command_template_loader.render_command_template("tasks", "migrate-example", "python-powershell", {})
        self.assertEqual(rendered, "python C:/dev/example/Migration/migrate_to_jems.py")


if __name__ == "__main__":
    unittest.main()
