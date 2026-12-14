"""End to end: #go sweeps the acme demo mailbox through #hub, in a
temporary copy of the demo client, and files tasks, a receipt, a calendar
event, and a reply in the right thread.

    cd demo
    python -m unittest test_demo
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEMO = Path(__file__).resolve().parent
ROOT = DEMO.parent
SWEEP = ROOT / "synthesizers" / "go" / "sweep.py"


class DemoSweepTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clients = Path(tmp.name)
        subprocess.run([sys.executable, str(DEMO / "reset_demo.py"), str(self.clients)],
                       check=True, capture_output=True)
        self.acme = self.clients / "acme"
        self.env = {**os.environ, "JEMS_CLIENTS_ROOT": str(self.clients), "PYTHONIOENCODING": "utf-8"}

    def sweep(self, *flags):
        result = subprocess.run(
            [sys.executable, str(SWEEP), "--client", "acme", "--instance", "home", *flags],
            cwd=SWEEP.parent, env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_a_dry_run_changes_nothing(self):
        before = (self.acme / "tasks.md").read_text(encoding="utf-8")
        output = self.sweep()
        self.assertIn("would file task for 'Sam Family' (#family)", output)
        self.assertEqual((self.acme / "tasks.md").read_text(encoding="utf-8"), before)
        self.assertEqual(list((self.acme / "drive").rglob("*")), [])

    def test_a_committed_sweep_files_everything_through_the_hub(self):
        self.sweep("--commit")
        tasks = (self.acme / "tasks.md").read_text(encoding="utf-8")
        for title in ("Sam Family #family", "Example Shop", "Club Secretary #club"):
            self.assertIn(title, tasks)
        # The reply is a subtask of Sam's task, not of whichever task is above it.
        sam_task = tasks.split("Sam Family #family", 1)[1].split("\n## ", 1)[0]
        self.assertIn("New reply received", sam_task)
        self.assertIn("Robin can bring the big blanket", sam_task)
        # #files saved the receipt; #calendar has the meeting.
        self.assertTrue((self.acme / "drive" / "receipts" / "receipt-1001.pdf").exists())
        events = json.loads((self.acme / "calendar" / "events.json").read_text(encoding="utf-8"))
        self.assertIn("Club planning meeting", json.dumps(events))

    def test_a_second_sweep_files_nothing_new(self):
        self.sweep("--commit")
        first = (self.acme / "tasks.md").read_text(encoding="utf-8")
        output = self.sweep("--commit")
        self.assertNotIn("+ file task", output)
        self.assertEqual((self.acme / "tasks.md").read_text(encoding="utf-8").count("Sam Family"),
                         first.count("Sam Family"))


if __name__ == "__main__":
    unittest.main()
