import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import cli


class CliTest(unittest.TestCase):
    def test_unknown_tool_prints_usage(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["nope", "x"]), 1)
        self.assertIn("Usage", out.getvalue())

    def test_go_sweep_runs_the_sweep_script(self):
        with patch("cli.subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertEqual(cli.main(["go", "sweep", "--client", "acme"]), 0)
        command = run.call_args.args[0]
        self.assertTrue(command[1].endswith("sweep.py"))
        self.assertEqual(command[2:], ["--client", "acme"])

    def test_tasks_forwards_every_action(self):
        with patch("cli.subprocess.run") as run:
            run.return_value.returncode = 0
            cli.main(["tasks", "list", "--client", "acme"])
        self.assertEqual(run.call_args.args[0][2:], ["list", "--client", "acme"])

    def test_unset_clients_root_defaults_to_the_demo(self):
        with patch.dict("os.environ", {"JEMS_CLIENTS_ROOT": ""}), patch("cli.subprocess.run") as run:
            run.return_value.returncode = 0
            cli.main(["go", "sweep", "--client", "acme"])
            self.assertEqual(run.call_args.kwargs["env"]["JEMS_CLIENTS_ROOT"], str(cli.DEMO_CLIENTS_ROOT))

    def test_set_clients_root_is_kept(self):
        with patch.dict("os.environ", {"JEMS_CLIENTS_ROOT": "elsewhere"}), patch("cli.subprocess.run") as run:
            run.return_value.returncode = 0
            cli.main(["go", "sweep", "--client", "acme"])
            self.assertEqual(run.call_args.kwargs["env"]["JEMS_CLIENTS_ROOT"], "elsewhere")

    def test_request_hands_the_envelope_to_the_broker(self):
        with patch("sys.stdin", io.StringIO("{}")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["request"]), 0)
        reply = json.loads(out.getvalue())
        self.assertEqual((reply["status"], reply["error"]["code"]), ("rejected", "INVALID_ENVELOPE"))


if __name__ == "__main__":
    unittest.main()
