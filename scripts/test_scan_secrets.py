"""Tests for the client-name check in scan_secrets.py. Run from scripts/:
python -m unittest test_scan_secrets
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import scan_secrets


def make_client(root: Path, name: str, marker: str = "jems.json") -> None:
    (root / name).mkdir(parents=True)
    (root / name / marker).write_text("{}", encoding="utf-8")


class ClientNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "engine"
        self.repo.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in ("JEMS_CLIENT_NAME_ROOTS", "JEMS_CLIENTS_ROOT", "JEMS_CLIENT_NAMES")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_names_come_from_sibling_roots_and_term_file(self):
        make_client(self.base / "jems-dev", "northwind")
        make_client(self.base / "jems-dev", "dev")
        make_client(self.base / "jems-demo", "acme", ".secrets-map.json")
        (self.base / "jems-dev" / "docs").mkdir()  # not a client: no marker
        make_client(self.base / "clients-fabrikam", "jems-clients-fabrikam")
        (self.repo / ".client-names.txt").write_text("# local only\ncontoso\n", encoding="utf-8")
        names = scan_secrets.client_names(self.repo, {})
        self.assertEqual(names, {"northwind", "fabrikam", "contoso"})

    def test_allow_list_and_min_length(self):
        make_client(self.base / "jems-dev", "northwind")
        make_client(self.base / "jems-dev", "zz")
        names = scan_secrets.client_names(self.repo, {"allow": ["Northwind"]})
        self.assertEqual(names, set())

    def test_no_clients_root_gives_no_names(self):
        self.assertEqual(scan_secrets.client_names(self.repo, {}), set())
        self.assertIsNone(scan_secrets.client_name_matcher(set()))

    def test_env_names_and_explicit_roots(self):
        other = self.base / "elsewhere"
        make_client(other, "tailspin")
        make_client(self.base / "jems-dev", "northwind")  # ignored: explicit roots replace siblings
        with mock.patch.dict(os.environ, {"JEMS_CLIENT_NAME_ROOTS": str(other), "JEMS_CLIENT_NAMES": "contoso, wingtip"}):
            names = scan_secrets.client_names(self.repo, {})
        self.assertEqual(names, {"tailspin", "contoso", "wingtip"})

    def test_detection_uses_word_boundaries_and_contexts(self):
        matcher = scan_secrets.client_name_matcher({"nw", "nw-east", "northwind"})
        find = scan_secrets.find_client_names
        self.assertEqual(find("Deploy Northwind today", matcher, []), ["Northwind"])
        self.assertEqual(find("see jems-clients-northwind/docs", matcher, []), ["northwind"])
        self.assertEqual(find("site nw-east and nw", matcher, []), ["nw-east", "nw"])
        self.assertEqual(find("northwindy and snw", matcher, []), [])
        self.assertEqual(find("the jems-nw product and nw", matcher, ["jems-nw"]), ["nw"])


class MainModeTest(unittest.TestCase):
    """Runs main() in a throwaway git repo beside an invented clients root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        make_client(base / "jems-dev", "northwind")
        self.repo = base / "engine"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.cwd = os.getcwd()
        os.chdir(self.repo)
        env = {k: v for k, v in os.environ.items()
               if k not in ("JEMS_CLIENT_NAME_ROOTS", "JEMS_CLIENTS_ROOT", "JEMS_CLIENT_NAMES")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def run_main(self, settings: dict | None, added: str, path: str = "docs/a.md") -> tuple[int, str]:
        if settings is not None:
            Path(".secret-scan.json").write_text(json.dumps(settings), encoding="utf-8")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(added + "\n", encoding="utf-8")
        subprocess.run(["git", "add", path], check=True)
        err = io.StringIO()
        with redirect_stderr(err):
            code = scan_secrets.main()
        return code, err.getvalue()

    def test_off_by_default(self):
        code, err = self.run_main(None, "Notes for Northwind")
        self.assertEqual((code, err), (0, ""))

    def test_warn_reports_without_blocking(self):
        code, err = self.run_main({"client_names": {"mode": "warn"}}, "Notes for Northwind")
        self.assertEqual(code, 0)
        self.assertIn("docs/a.md:1: client name (Northwind)", err)

    def test_fail_blocks(self):
        code, err = self.run_main({"client_names": {"mode": "fail"}}, "Notes for Northwind")
        self.assertEqual(code, 1)
        self.assertIn("client name (Northwind)", err)

    def test_paths_limit_the_check(self):
        settings = {"client_names": {"mode": "fail", "paths": ["docs/"]}}
        code, _ = self.run_main(settings, "Notes for Northwind", path="northwind/notes.md")
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
