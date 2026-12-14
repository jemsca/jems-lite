"""The tool template answers `template.health` before its other checks."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("template_request_handler", _HERE / "request_handler.py")
handler = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler)


def _request(capability, data=None):
    return {"protocol": "jems.request.v1", "request_id": "r1", "client": "example",
            "caller": "webapp", "capability": capability, "input": {} if data is None else data}


class TemplateHealthTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        (Path(directory.name) / "example").mkdir()
        (Path(directory.name) / "example" / "jems.json").write_text(json.dumps(
            {"tools": {handler.TOOL: {"instances": {"x": {"provider": "local"}}}}}))
        environment = patch.dict(os.environ, {"JEMS_CLIENTS_ROOT": directory.name})
        environment.start()
        self.addCleanup(environment.stop)
        secrets = patch("shared.config.secrets_manifest.required_secrets", return_value=[])
        secrets.start()
        self.addCleanup(secrets.stop)

    def test_health_answers(self):
        answer = handler.handle_request(_request(f"{handler.TOOL}.health"), target_instance="x")
        self.assertEqual(answer["status"], "succeeded", answer)
        self.assertEqual((answer["result"]["tool"], answer["result"]["instance"], answer["result"]["state"]),
                         (handler.TOOL, "x", "ok"))

    def test_health_takes_no_input(self):
        answer = handler.handle_request(_request(f"{handler.TOOL}.health", {"x": 1}), target_instance="x")
        self.assertEqual(answer["error"]["code"], "INVALID_INPUT")

    def test_other_capabilities_are_unknown_until_added(self):
        answer = handler.handle_request(_request(f"{handler.TOOL}.other"), target_instance="x")
        self.assertEqual(answer["error"]["code"], "UNKNOWN_CAPABILITY")

    def test_manifest_entry_is_a_read_that_requires_views_view(self):
        (entry,) = json.loads((_HERE / "manifest_entries.json").read_text())
        self.assertEqual((entry["name"], entry["target_tool"]), (f"{handler.TOOL}.health", handler.TOOL))
        self.assertEqual((entry["effect"], entry["requires"]), ("read", ["views.view"]))
        self.assertEqual(entry["input_schema"]["properties"], {})


if __name__ == "__main__":
    unittest.main()
