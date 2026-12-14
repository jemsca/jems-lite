"""Offline tests for the per-page-request read cache (request_cache.py) as
the broker uses it: repeated plain reads run once, writes empty it, and
nothing changes without it."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import request_broker
import request_cache

HANDLER = (
    "import json, os, sys, time\n"
    "request = json.load(sys.stdin)\n"
    "with open(os.environ['NOTES_RUNS'], 'a') as runs:\n"
    "    runs.write(request['capability'] + '\\n')\n"
    "time.sleep(float(os.environ.get('NOTES_SLEEP', '0')))\n"
    "result = {'input': request['input'], 'cache': os.environ.get('JEMS_HUB_REQUEST_CACHE', ''),\n"
    "          'held': os.environ.get('JEMS_HUB_REQUEST_HELD', '')}\n"
    "status = 'failed' if request['input'].get('q') == 'fail' else 'succeeded'\n"
    "print(json.dumps({'protocol': 'jems.response.v1', 'request_id': request['request_id'],\n"
    "                  'status': status, 'result': result}))\n"
)


class TestRequestCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.clients_root, self.jems_root = root / "clients", root / "jems"
        handler = self.jems_root / "tools" / "notes" / "request_handler.py"
        handler.parent.mkdir(parents=True)
        handler.write_text(HANDLER, encoding="utf-8")
        schema = {"type": "object", "properties": {"q": {"type": "string"}}, "additionalProperties": False}
        self.manifest = root / "manifest.json"
        self.manifest.write_text(json.dumps({"protocol": "jems.request.v1", "capabilities": [
            {"name": "notes.read", "target_tool": "notes", "effect": "read", "input_schema": schema},
            {"name": "notes.add", "target_tool": "notes", "effect": "write", "input_schema": {
                "type": "object", "properties": {"q": {"type": "string"}, "commit": {"type": "boolean"}},
                "additionalProperties": False}},
            {"name": "notes.secret", "target_tool": "notes", "effect": "read", "requires": ["notes.view"],
             "input_schema": schema},
            {"name": "tables.read_table", "target_tool": "notes", "effect": "read", "input_schema": schema},
            {"name": "audit.record_event", "target_tool": "notes", "effect": "write", "input_schema": schema},
            {"name": "audit.list_events", "target_tool": "notes", "effect": "read", "input_schema": schema},
            {"name": "notes.rows", "target_tool": "notes", "effect": "read", "input_schema": {
                "type": "object", "properties": {"table": {"type": "string"}, "where": {"type": "array"}},
                "additionalProperties": False}},
        ]}), encoding="utf-8")
        route = {"enabled": True, "target_tool": "notes", "target_instance": "main",
                 "allowed_callers": ["widgets", "reports", "tasks", "iam"]}
        config = self.clients_root / "example" / "jems.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({
            "tools": {"notes": {"instances": {"main": {"connector": "local"}}},
                      "hub": {"permission_gate": {"mode": "enforce", "iam_instance": "main"}}},
            "tool_requests": {"notes.read": route, "notes.add": route, "notes.secret": route, "notes.rows": route,
                              "tables.read_table": route, "audit.record_event": route,
                              "audit.list_events": route},
        }), encoding="utf-8")
        self.runs = root / "runs.txt"
        self.cache = root / "cache"
        self.cache.mkdir(mode=0o700)
        os.chmod(root, 0o700)
        env = patch.dict(os.environ, {"NOTES_RUNS": str(self.runs), request_cache.CACHE_ENV: str(self.cache)})
        env.start()
        self.addCleanup(env.stop)
        self.n = 0

    def ask(self, capability="notes.read", q="a", caller="widgets", actor="alice@example.com", **more):
        self.n += 1
        return request_broker.handle_request(
            {"protocol": "jems.request.v1", "request_id": f"r-{self.n}", "client": "example", "caller": caller,
             "capability": capability, "input": {"q": q, **more}, "actor": {"kind": "human", "id": actor}},
            manifest_path=self.manifest, clients_root=self.clients_root, jems_root=self.jems_root)

    def ran(self):
        return self.runs.read_text(encoding="utf-8").split() if self.runs.exists() else []

    def test_a_repeated_read_runs_once_and_answers_with_its_own_request_id(self):
        first, second = self.ask(), self.ask()
        self.assertEqual(self.ran(), ["notes.read"])
        self.assertEqual(second["result"], first["result"])
        self.assertEqual((first["request_id"], second["request_id"]), ("r-1", "r-2"))

    def test_the_kept_answer_is_the_printed_text_not_encoded_again(self):
        # A dashboard's reads are megabytes of records: the cache keeps the
        # text the target printed, and the repeat answers the same.
        encode = request_cache.json.dumps
        encoded = []
        with patch.object(request_cache.json, "dumps",
                          side_effect=lambda value, *a, **k: encoded.append(value) or encode(value, *a, **k)):
            first = self.ask()
        self.assertFalse([v for v in encoded if isinstance(v, dict) and "response" in v])
        second = self.ask()
        self.assertEqual(self.ran(), ["notes.read"])
        self.assertEqual(second, {**first, "request_id": "r-2"})
        kept = [p for p in self.cache.iterdir() if p.is_file() and not p.name.startswith((".", "generation"))
                and p.suffix != ".lock"]
        self.assertTrue(any(json.loads(p.read_text(encoding="utf-8")).get("response", {}).get("result")
                            == first["result"] for p in kept))

    def test_another_person_or_caller_is_never_given_the_answer(self):
        self.ask(actor="alice@example.com")
        self.ask(actor="carol@example.com")
        self.ask(caller="reports")
        self.assertEqual(self.ran(), ["notes.read"] * 3)

    def test_a_caller_free_read_is_one_entry_for_every_caller_that_may_ask(self):
        """#tasks' records do not depend on the caller (#filter's and
        #schedule's reads of one window); every call is still checked."""
        with patch.object(request_broker.request_cache, "_CALLER_FREE", frozenset({"notes.read"})):
            first = self.ask(caller="widgets")
            second = self.ask(caller="reports")
            refused = self.ask(caller="someone_else")
            other_person = self.ask(caller="reports", actor="carol@example.com")
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])
        self.assertEqual(second["result"], first["result"])
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(other_person["status"], "succeeded")
        self.assertIn("tasks.list_task_records", request_cache._CALLER_FREE)

    def test_the_permission_gate_still_decides_every_cached_read(self):
        asked = []

        def iam(root, envelope, gate, ctx, email, keys, kind, **scope):
            asked.append(email)
            return keys[0] if email == "alice@example.com" else None

        with patch.object(request_broker, "_iam_held", side_effect=iam):
            first = self.ask("notes.secret")
            second = self.ask("notes.secret")
            refused = self.ask("notes.secret", actor="bob@example.com")
        self.assertEqual(self.ran(), ["notes.secret"])
        self.assertEqual(second["result"], first["result"])
        self.assertEqual(refused["error"]["code"], "PERMISSION_DENIED")
        self.assertEqual(asked, ["alice@example.com", "alice@example.com", "bob@example.com"])

    def test_another_input_runs_again(self):
        self.ask(q="a")
        self.ask(q="b")
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])

    def test_a_narrowed_read_is_keyed_on_its_where(self):
        """#tasks narrows its task-table reads with tables.read_table's
        `where`: a read with other criteria must never get another's rows."""
        def rows(where):
            self.n += 1
            return request_broker.handle_request(
                {"protocol": "jems.request.v1", "request_id": f"r-{self.n}", "client": "example",
                 "caller": "widgets", "capability": "notes.rows", "input": {"table": "tasks", "where": where},
                 "actor": {"kind": "human", "id": "alice@example.com"}},
                manifest_path=self.manifest, clients_root=self.clients_root, jems_root=self.jems_root)
        day = [{"column": "planned_start", "op": "between", "value": ["2026-11-25", "2026-11-27"]}]
        week = [{"column": "planned_start", "op": "between", "value": ["2026-11-20", "2026-11-27"]}]
        first, again, other = rows(day), rows(day), rows(week)
        self.assertEqual(self.ran(), ["notes.rows", "notes.rows"])
        self.assertEqual(again["result"], first["result"])
        self.assertEqual(other["result"]["input"]["where"], week)

    def test_a_write_empties_the_cache_and_runs_without_it(self):
        self.ask()
        written = self.ask("notes.add")
        self.ask()
        self.assertEqual(self.ran(), ["notes.read", "notes.add", "notes.read"])
        self.assertEqual(written["result"]["cache"], "")

    def test_a_refused_call_is_not_cached_or_run(self):
        refused = self.ask(caller="someone_else")
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(self.ran(), [])
        self.assertEqual([p for p in self.cache.iterdir() if p.suffix == ".json"], [])

    def test_an_audited_read_always_runs(self):
        with patch.object(request_broker.audit_capture, "capture_mode", return_value="read"), \
                patch.object(request_broker, "_record_audit") as record:
            self.ask()
            self.ask()
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])
        self.assertEqual(record.call_count, 2)

    def test_off_without_the_directory(self):
        for value in ("", "off", str(self.cache / "missing")):
            with patch.dict(os.environ, {request_cache.CACHE_ENV: value}):
                self.ask()
        self.assertEqual(self.ran(), ["notes.read"] * 3)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX owners and modes")
    def test_a_directory_others_can_open_is_not_used(self):
        os.chmod(self.cache, 0o770)
        self.ask()
        self.ask()
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])
        os.chmod(self.cache, 0o700)
        os.chmod(self.cache.parent, 0o777)
        self.assertIsNone(request_cache.directory())
        os.chmod(self.cache.parent, 0o700)

    def test_a_read_that_saw_a_write_is_not_kept(self):
        entry = "k"
        started = request_cache.generation(self.cache)
        request_cache.invalidate(self.cache)
        request_cache.store(self.cache, entry, started, {"status": "succeeded", "result": {}})
        self.assertIsNone(request_cache.lookup(self.cache, entry, "r-9"))

    def test_an_entry_from_an_older_generation_is_ignored(self):
        request_cache.store(self.cache, "k", request_cache.generation(self.cache), {"status": "succeeded", "result": 1})
        self.assertEqual(request_cache.lookup(self.cache, "k", "r-9")["result"], 1)
        (self.cache / "generation").write_text("5", encoding="ascii")
        self.assertIsNone(request_cache.lookup(self.cache, "k", "r-9"))

    def side_by_side(self, count=4, q="a", capability="notes.read"):
        """`count` reads asked at once from threads (each its own lock
        handle, as separate processes would have), in request id order."""
        answers = {}

        def one(n):
            answers[n] = request_broker.handle_request(
                {"protocol": "jems.request.v1", "request_id": f"p-{n}", "client": "example", "caller": "widgets",
                 "capability": capability, "input": {"q": q}, "actor": {"kind": "human", "id": "alice@example.com"}},
                manifest_path=self.manifest, clients_root=self.clients_root, jems_root=self.jems_root)

        threads = [threading.Thread(target=one, args=(n,)) for n in range(count)]
        with patch.dict(os.environ, {"NOTES_SLEEP": "0.4"}):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return [answers[n] for n in range(count)]

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_the_same_read_asked_side_by_side_runs_once(self):
        answers = self.side_by_side()
        self.assertEqual(self.ran(), ["notes.read"])
        self.assertEqual([a["request_id"] for a in answers], [f"p-{n}" for n in range(4)])
        self.assertEqual({json.dumps(a["result"], sort_keys=True) for a in answers}, {json.dumps(answers[0]["result"], sort_keys=True)})
        self.assertEqual({a["status"] for a in answers}, {"succeeded"})

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_the_answer_with_sharing_is_the_answer_without_it(self):
        shared = self.side_by_side()
        with patch.dict(os.environ, {request_cache.CACHE_ENV: "off"}):
            alone = self.side_by_side()
        self.assertEqual(self.ran(), ["notes.read"] * 5)
        for with_sharing, without in zip(shared, alone):
            self.assertEqual({**with_sharing["result"], "cache": "", "held": ""}, {**without["result"], "cache": "", "held": ""})

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_a_waiter_runs_the_read_itself_when_the_first_kept_nothing(self):
        answers = self.side_by_side(count=2, q="fail")
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])
        self.assertEqual([a["status"] for a in answers], ["failed", "failed"])

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_a_waiter_runs_the_read_itself_after_a_write(self):
        first = self.ask()  # learn the key, then clear it
        entry = next(p.stem for p in self.cache.iterdir() if p.suffix == ".json")
        request_cache.invalidate(self.cache)
        held = request_cache.claim(self.cache, entry, "notes.read")
        done = []
        waiter = threading.Thread(target=lambda: done.append(self.ask()))
        waiter.start()
        time.sleep(0.2)
        started = request_cache.generation(self.cache)
        request_cache.store(self.cache, entry, started, first)
        request_cache.invalidate(self.cache)  # a write while the first read ran
        held.release()
        waiter.join()
        self.assertEqual(self.ran(), ["notes.read", "notes.read"])
        self.assertEqual(done[0]["status"], "succeeded")

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_the_held_key_reaches_the_target_and_a_read_never_waits_for_itself(self):
        answer = self.ask()
        entry = next(p.stem for p in self.cache.iterdir() if p.suffix == ".json")
        self.assertEqual(answer["result"]["held"], entry)
        held = request_cache.claim(self.cache, entry, "notes.read")
        try:
            with patch.dict(os.environ, {request_cache.HELD_ENV: entry}):
                self.assertIsNone(request_cache.claim(self.cache, entry, "notes.read"))
        finally:
            held.release()

    @unittest.skipIf(request_cache.fcntl is None, "reads wait for each other only where fcntl is")
    def test_the_wait_is_bounded(self):
        held = request_cache.claim(self.cache, "k", "notes.read")
        try:
            started = time.monotonic()
            self.assertIsNone(request_cache.claim(self.cache, "k", "notes.read", wait_seconds=0.1))
            self.assertLess(time.monotonic() - started, 2)
        finally:
            held.release()
        again = request_cache.claim(self.cache, "k", "notes.read")
        self.assertFalse(again.waited)
        again.release()

    def test_iam_reads_and_hosts_without_fcntl_never_wait(self):
        self.assertIsNone(request_cache.claim(self.cache, "k", "iam.get_access"))
        with patch.object(request_cache, "fcntl", None):
            self.assertIsNone(request_cache.claim(self.cache, "k", "notes.read"))

    def test_a_write_drops_the_held_keys(self):
        env = {request_cache.CACHE_ENV: str(self.cache), request_cache.HELD_ENV: "k"}
        request_cache.without_cache(env)
        self.assertEqual(env, {})

    def test_an_audit_event_keeps_every_read_that_does_not_touch_the_log(self):
        """An access check that records its grant mid-page (an #audit event)
        must not make #tasks read its tables again, nor #iam look the
        person up again, nor any other read that neither read nor added to
        the log (Manage's and Analyze's reports beside the alerts' check);
        any other write empties them all."""
        self.ask("tables.read_table", caller="tasks")
        self.ask("tables.read_table", caller="iam")
        self.ask()
        self.ask("audit.record_event", caller="iam")
        self.ask("tables.read_table", caller="tasks")
        self.ask("tables.read_table", caller="iam")
        self.ask()
        self.assertEqual(self.ran(), ["tables.read_table", "tables.read_table", "notes.read", "audit.record_event"])
        self.ask("notes.add")
        self.ask("tables.read_table", caller="tasks")
        self.ask("tables.read_table", caller="iam")
        self.assertEqual(self.ran()[-3:], ["notes.add", "tables.read_table", "tables.read_table"])

    def test_a_read_whose_own_run_recorded_an_audit_event_is_not_kept(self):
        # alerts.list_alerts asks #iam, which records a human-only use: a
        # repeat must run again, and record again.
        ok = {"status": "succeeded", "result": 1}
        started = request_cache.generation(self.cache)
        with patch.dict(os.environ, {request_cache.HELD_ENV: "alerts,outer"}):
            self.ask("audit.record_event", caller="iam")  # inside the run of "alerts" (and "outer")
        request_cache.store(self.cache, "alerts", started, ok)
        request_cache.store(self.cache, "beside", started, ok)
        self.assertIsNone(request_cache.lookup(self.cache, "alerts", "r"))
        self.assertEqual(request_cache.lookup(self.cache, "beside", "r")["result"], 1)
        self.assertEqual(sorted(p.name for p in self.cache.iterdir() if p.name.endswith(".log-bound")),
                         ["alerts.log-bound", "outer.log-bound"])

    def test_a_read_of_the_audit_log_is_emptied_by_an_audit_event(self):
        self.ask("audit.list_events")
        self.ask("audit.list_events")
        self.ask("audit.record_event", caller="iam")
        self.ask("audit.list_events")
        self.assertEqual(self.ran(), ["audit.list_events", "audit.record_event", "audit.list_events"])

    def test_a_held_read_that_read_the_log_is_emptied_by_an_audit_event(self):
        started = request_cache.generation(self.cache)
        with patch.dict(os.environ, {request_cache.HELD_ENV: "inspector"}):
            self.ask("audit.list_events")  # the record inspector's history, inside its run
        request_cache.store(self.cache, "inspector", started, {"status": "succeeded", "result": 1})
        self.assertEqual(request_cache.lookup(self.cache, "inspector", "r")["result"], 1)
        request_cache.invalidate(self.cache, "audit.record_event")
        self.assertIsNone(request_cache.lookup(self.cache, "inspector", "r"))

    def test_every_kept_read_is_held_by_its_own_processes(self):
        # So a run of the #audit log inside it can mark it, even where reads
        # do not wait for each other (no fcntl).
        with patch.object(request_broker.request_cache, "fcntl", None):
            held = self.ask()["result"]["held"]
        self.assertEqual(len(held.split(",")), 1)
        self.assertEqual(len(held), 64)

    def test_a_dry_run_that_only_reads_leaves_the_cache_and_a_commit_empties_it(self):
        with patch.object(request_broker.request_cache, "_DRY_RUN_READS", frozenset({"notes.add"})):
            self.ask()
            epoch = request_cache.grant_epoch(self.cache)
            self.ask("notes.add", commit=False)
            self.ask()
            self.assertEqual(self.ran(), ["notes.read", "notes.add"])
            self.assertEqual(request_cache.grant_epoch(self.cache), epoch)
            self.ask("notes.add", commit=True)
            self.ask()
        self.assertEqual(self.ran(), ["notes.read", "notes.add", "notes.add", "notes.read"])
        self.ask("notes.add", commit=False)  # not a known read-only dry run: a write
        self.ask()
        self.assertEqual(self.ran()[-2:], ["notes.add", "notes.read"])

    def test_iam_reads_are_emptied_by_a_write_in_another_request(self):
        self.ask("tables.read_table", caller="iam")
        self.ask("tables.read_table", caller="tasks")
        request_cache.note_write("notes.add", Path(tempfile.mkdtemp(dir=self.cache.parent)))
        self.ask("tables.read_table", caller="iam")
        self.ask("tables.read_table", caller="tasks")
        self.assertEqual(self.ran(), ["tables.read_table"] * 3)

    def test_iam_checks_always_run_and_leave_the_cache(self):
        """A check may record an #audit event, so it is never answered from
        the cache, and it empties nothing."""
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest["capabilities"].append({"name": "iam.check_permission", "target_tool": "notes", "effect": "read",
                                         "input_schema": manifest["capabilities"][0]["input_schema"]})
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        config_path = self.clients_root / "example" / "jems.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["tool_requests"]["iam.check_permission"] = config["tool_requests"]["notes.read"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.ask()
        first, second = self.ask("iam.check_permission"), self.ask("iam.check_permission")
        self.ask()
        self.assertEqual(self.ran(), ["notes.read", "iam.check_permission", "iam.check_permission"])
        self.assertEqual(first["result"]["cache"], str(self.cache))
        self.assertEqual(second["result"]["input"], first["result"]["input"])

    def test_scopes_of_entries_and_generations(self):
        self.assertEqual(request_cache.scope({"caller": "tasks", "capability": "tables.read_table"}), request_cache.STORE)
        for envelope in ({"caller": "filter", "capability": "tables.read_table"},
                         {"caller": "tasks", "capability": "tasks.list_task_records"},
                         {"caller": "iam", "capability": "audit.list_approvals"},
                         {"caller": "webapp", "capability": "iam.get_access"}):
            self.assertEqual(request_cache.scope(envelope), request_cache.ALL)
        for envelope in ({"caller": "iam", "capability": "tables.read_table"},
                         {"caller": "iam", "capability": "contacts.list_contacts"}):
            self.assertEqual(request_cache.scope(envelope), request_cache.IAM)
        self.assertFalse(request_cache.keeps_answer("iam.check_permission"))
        self.assertTrue(request_cache.keeps_answer("tables.read_table"))
        ok = {"status": "succeeded", "result": 1}
        for kind in (request_cache.ALL, request_cache.STORE):
            request_cache.store(self.cache, "k", request_cache.generation(self.cache, kind), ok, kind)
        request_cache.invalidate(self.cache, "audit.record_event")
        self.assertEqual(request_cache.lookup(self.cache, "k", "r", request_cache.ALL)["result"], 1)
        self.assertEqual(request_cache.lookup(self.cache, "k", "r", request_cache.STORE)["result"], 1)
        with patch.dict(os.environ, {request_cache.HELD_ENV: "k"}):
            request_cache.mark_log(self.cache)  # a run of "k" read the log after all
        request_cache.invalidate(self.cache, "audit.record_event")
        self.assertIsNone(request_cache.lookup(self.cache, "k", "r", request_cache.ALL))
        self.assertEqual(request_cache.lookup(self.cache, "k", "r", request_cache.STORE)["result"], 1)
        request_cache.invalidate(self.cache, "tasks.upsert_task_record")
        self.assertIsNone(request_cache.lookup(self.cache, "k", "r", request_cache.STORE))
        self.assertEqual([p for p in self.cache.iterdir() if p.suffix == ".json"], [])

    def test_iam_entries_survive_an_audit_event_and_no_other_write(self):
        ok = {"status": "succeeded", "result": 1}
        request_cache.store(self.cache, "p", request_cache.generation(self.cache, request_cache.IAM), ok,
                            request_cache.IAM)
        request_cache.invalidate(self.cache, "audit.record_event")
        self.assertEqual(request_cache.lookup(self.cache, "p", "r", request_cache.IAM)["result"], 1)
        request_cache.invalidate(self.cache, "groups.add_member")
        self.assertIsNone(request_cache.lookup(self.cache, "p", "r", request_cache.IAM))

    def epoch(self):
        return request_cache.grant_epoch(self.cache)

    @unittest.skipUnless(hasattr(os, "getuid"), "the default epoch folder is named for the POSIX user")
    def test_every_write_changes_the_grant_epoch_before_and_after_it_runs(self):
        seen = []
        real = request_broker._run_target

        def target(*args, **kwargs):
            seen.append(self.epoch())
            return real(*args, **kwargs)

        self.assertEqual(self.epoch(), "")
        self.ask()
        self.assertEqual(self.epoch(), "")
        with patch.object(request_broker, "_run_target", side_effect=target):
            self.ask("notes.add")
        self.assertNotIn(seen[0], ("", self.epoch()))
        before = self.epoch()
        self.ask("audit.record_event", caller="iam")
        self.assertEqual(self.epoch(), before)
        # Without a request cache too (a command line, a write's own processes).
        folder = self.cache.parent / f"jems-request-cache-{os.getuid()}"
        folder.mkdir(mode=0o700)
        with patch.dict(os.environ, {request_cache.CACHE_ENV: "off"}), \
                patch.object(request_broker.request_cache.tempfile, "gettempdir", return_value=str(self.cache.parent)):
            self.ask("notes.add")
        self.assertEqual(self.epoch(), before)
        self.assertNotIn(request_cache.grant_epoch(folder / "a-request"), ("", None))

    def test_only_a_declared_write_changes_the_data_epoch(self):
        # The webapp's cached dashboards ask one file whether anything changed.
        data = lambda: request_cache.data_epoch(self.cache.parent)  # noqa: E731
        self.assertEqual(data(), "")
        self.ask()
        self.ask("notes.rows")
        self.assertEqual(data(), "")
        seen = []
        real = request_broker._run_target

        def target(*args, **kwargs):
            seen.append(data())
            return real(*args, **kwargs)

        with patch.object(request_broker, "_run_target", side_effect=target):
            self.ask("notes.add")
        after = data()
        self.assertNotIn(seen[0], ("", after))  # before it ran, and again after
        self.ask("audit.record_event", caller="iam")
        self.ask()
        self.assertEqual(data(), after)
        with patch.object(request_broker, "_iam_held", return_value=None):
            self.ask("notes.secret")
        self.assertEqual(data(), after)

    def test_a_dry_run_leaves_the_data_epoch_and_a_commit_changes_it(self):
        # Manage asks #tasks for the Automatic steps due as a dry run on every render; its live
        # poll (refresh_on_write) would fetch it again every few seconds if that changed the version.
        data = lambda: request_cache.data_epoch(self.cache.parent)  # noqa: E731
        self.ask("notes.add", commit=False)
        self.assertEqual(data(), "")
        self.assertNotIn(self.epoch(), ("", None))  # #iam's grant epoch still moves, as for any write
        self.ask("notes.add", commit=True)
        committed = data()
        self.assertNotEqual(committed, "")
        self.ask("notes.add", commit=False)
        self.assertEqual(data(), committed)
        self.ask("notes.add")  # no commit key: a write, as before
        self.assertNotEqual(data(), committed)

    def test_a_refused_write_does_not_change_the_grant_epoch(self):
        with patch.object(request_broker, "_iam_held", return_value=None):
            self.assertEqual(self.ask("notes.secret")["error"]["code"], "PERMISSION_DENIED")
        self.assertEqual(self.epoch(), "")

    @unittest.skipUnless(hasattr(os, "getuid"), "the default epoch folder is named for the POSIX user")
    def test_the_default_epoch_folder_must_be_private(self):
        folder = self.cache.parent / f"jems-request-cache-{os.getuid()}"
        with patch.object(request_cache.tempfile, "gettempdir", return_value=str(self.cache.parent)):
            self.assertIsNone(request_cache._epoch_folder(None))
            folder.mkdir(mode=0o755)
            os.chmod(folder, 0o755)
            self.assertIsNone(request_cache._epoch_folder(None))
            os.chmod(folder, 0o700)
            self.assertEqual(request_cache._epoch_folder(None), folder)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX owners and modes")
    def test_the_host_folder_is_private_and_shared_by_every_request(self):
        folder = request_cache.host_folder(self.cache, "iam-lookups")
        self.assertEqual(folder, self.cache.parent / "iam-lookups")
        self.assertEqual(folder.stat().st_mode & 0o077, 0)
        self.assertEqual(request_cache.host_folder(self.cache, "iam-lookups"), folder)
        os.chmod(folder, 0o755)
        self.assertIsNone(request_cache.host_folder(self.cache, "iam-lookups"))

    def test_an_iam_generation_carries_the_epoch_and_a_write_is_counted(self):
        self.assertFalse(request_cache.written(self.cache, request_cache.IAM))
        self.assertEqual(request_cache.generation_epoch(request_cache.generation(self.cache, request_cache.IAM)), "")
        request_cache.note_write("tasks.update_task", self.cache)
        epoch = request_cache.grant_epoch(self.cache)
        self.assertTrue(epoch)
        self.assertEqual(request_cache.generation_epoch(request_cache.generation(self.cache, request_cache.IAM)), epoch)
        self.assertIsNone(request_cache.generation_epoch(None))
        self.assertIsNone(request_cache.generation_epoch(3))
        request_cache.invalidate(self.cache, "audit.record_event")
        self.assertFalse(request_cache.written(self.cache, request_cache.IAM))
        request_cache.invalidate(self.cache, "tasks.update_task")
        self.assertTrue(request_cache.written(self.cache, request_cache.IAM))

    def test_side_effect_reads_are_never_cached(self):
        self.assertFalse(request_cache.cacheable({"name": "aide.ask", "effect": "read"}))
        self.assertFalse(request_cache.cacheable({"name": "notes.talk", "effect": "read", "stream": True}))
        self.assertFalse(request_cache.cacheable({"name": "notes.add", "effect": "write"}))
        self.assertTrue(request_cache.cacheable({"name": "notes.read", "effect": "read"}))


if __name__ == "__main__":
    unittest.main()
