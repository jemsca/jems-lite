"""Offline tests for cli.py - patches CLIENTS_ROOT to a temp directory (never touches the real C:/clients) and mocks only DynalistClient's network-touching methods (read_doc/insert_node), keeping its real static helpers (index_nodes/find_child_by_content) so the tests exercise real lookup logic, never the real API."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cli
import task_fields

DynalistClient, _ = cli.connector_loader.load_connector("dynalist", cli.PROVIDERS_ROOT)
MarkdownClient, _ = cli.connector_loader.load_connector("markdown", cli.PROVIDERS_ROOT)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def _write_dynalist_fixture(
    clients_root: Path, client: str = "jems", context: str = "jems",
    file_id_env: str = "DYNALIST_JEMS_FILE_ID", buckets=None,
    new_item_bucket: str = "To Do", tag_sets=None,
    task_ids=None, status_buckets=None, checkboxes=None,
) -> None:
    context_config = {
        "buckets": buckets or ["Doing", "To Do", "Recurring", "Automate"],
        "new_item_bucket": new_item_bucket,
        "tag_sets": tag_sets or [],
    }
    if task_ids is not None:
        context_config["task_ids"] = task_ids
    if status_buckets is not None:
        context_config["status_buckets"] = status_buckets
    if checkboxes is not None:
        context_config["checkboxes"] = checkboxes
    _write_json(clients_root / client / "tasks.json", {
        "client": client,
        "task_system": "kanban",
        "contexts": {context: context_config},
    })
    _write_json(clients_root / client / "jems.json", {
        "client": client,
        "tools": {"tasks": {"instances": {context: {"connector": "dynalist", "file_id_env": file_id_env}}}},
    })


def _fake_doc():
    return {
        "nodes": [
            {"id": "root", "content": "Root", "children": ["doing", "todo", "recurring"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "todo", "content": "To Do", "children": []},
            {"id": "recurring", "content": "Recurring", "children": []},
            {"id": "t1", "content": "Existing task", "checked": False, "children": []},
        ]
    }


# The session's own JEMS_AI_SIGNATURE (a personal agent sets it in its
# environment) would sign every AI note these tests check: clear it for the run.
# Not a started patch: several tests clean up with patch.stopall().
_SAVED_SIGNATURE = None


def setUpModule():
    global _SAVED_SIGNATURE
    _SAVED_SIGNATURE = os.environ.pop("JEMS_AI_SIGNATURE", None)


def tearDownModule():
    if _SAVED_SIGNATURE is not None:
        os.environ["JEMS_AI_SIGNATURE"] = _SAVED_SIGNATURE


class TestAddTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_dynalist_fixture(clients_root)

        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)

        insert_patcher = patch.object(DynalistClient, "insert_node", return_value="new1")
        self.mock_insert = insert_patcher.start()
        self.addCleanup(insert_patcher.stop)

    def test_add_to_default_bucket_uses_context_override(self):
        cli.add_task("jems", "jems", "Write the engine")
        # context's new_item_bucket ("To Do") overrides kanban.json's own default ("Inbox")
        args, kwargs = self.mock_insert.call_args
        self.assertEqual(args[0], "fake-file-id")
        self.assertEqual(args[1], "todo")
        self.assertEqual(args[2], "Write the engine")
        self.assertEqual(kwargs["index"], 0)
        self.assertEqual(kwargs["color"], 1)  # kanban.json's new_item color is "red"

    def test_add_to_explicit_bucket(self):
        cli.add_task("jems", "jems", "Iterate on the design", bucket="Recurring")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[1], "recurring")

    def test_lagging_listing_is_re_read_until_the_parent_appears(self):
        class Lagging:
            listing_may_lag = True

            def __init__(self):
                self.reads = 0

            def read_doc(self, ref):
                self.reads += 1
                ids = ["root"] + (["77"] if self.reads >= 3 else [])
                return {"nodes": [{"id": i} for i in ids]}

            @staticmethod
            def index_nodes(nodes):
                return {n["id"]: n for n in nodes}

        provider, slept = Lagging(), []
        with unittest.mock.patch.object(cli, "_sleep", slept.append):
            _, by_id = cli._read_doc_with_node(provider, Lagging, "ref", "77")
        self.assertIn("77", by_id)
        self.assertEqual((provider.reads, slept), (3, [1.0, 2.0]))

        provider, slept = Lagging(), []
        Lagging.listing_may_lag = False
        with unittest.mock.patch.object(cli, "_sleep", slept.append):
            _, by_id = cli._read_doc_with_node(provider, Lagging, "ref", "77")
        self.assertNotIn("77", by_id)
        self.assertEqual((provider.reads, slept), (1, []))

    def test_new_item_position_and_colour_apply_only_to_top_level_tasks(self):
        cli.add_task("jems", "jems", "A parent task")
        cli.add_task("jems", "jems", "A child step", parent="t1")
        parent_call, child_call = self.mock_insert.call_args_list
        self.assertEqual((parent_call.kwargs["index"], parent_call.kwargs["color"]), (0, 1))
        self.assertEqual((child_call.kwargs["index"], child_call.kwargs["color"]), (-1, 0))

    def test_checkbox_settings_apply_to_parent_tasks_and_children(self):
        _write_dynalist_fixture(
            cli.CLIENTS_ROOT,
            checkboxes={"parent_tasks": False, "child_steps": True},
        )
        cli.add_task("jems", "jems", "A parent task")
        cli.add_task("jems", "jems", "A child step", parent="t1")
        self.assertEqual(
            [call.kwargs["checkbox"] for call in self.mock_insert.call_args_list],
            [False, True],
        )

    def test_invalid_checkbox_configuration_fails_before_writing(self):
        _write_dynalist_fixture(
            cli.CLIENTS_ROOT,
            checkboxes={"parent_tasks": "false"},
        )
        with self.assertRaisesRegex(SystemExit, "checkboxes"):
            cli.add_task("jems", "jems", "A task")
        self.mock_insert.assert_not_called()

    def test_add_to_unknown_bucket_raises(self):
        with self.assertRaises(SystemExit):
            cli.add_task("jems", "jems", "Something", bucket="Automate")  # not created yet

    def test_start_end_custom_fields_and_attachments_compose_onto_the_note(self):
        cli.add_task(
            "jems", "jems", "Muck heading 12", note="free text",
            start="2026-11-05T07:00:00", end="2026-11-05T15:00:00",
            custom_fields={"bucket_count": 12}, attachments=["files/hazard1.jpg"],
        )
        _, kwargs = self.mock_insert.call_args
        self.assertEqual(
            task_fields.split_structured_fields(kwargs["note"]),
            (None, "2026-11-05T07:00:00", "2026-11-05T15:00:00",
             {"bucket_count": "12"}, ["files/hazard1.jpg"], "free text"),
        )


class TestParseCustomFieldArgs(unittest.TestCase):
    def test_empty_list(self):
        self.assertEqual(cli._parse_custom_field_args([]), {})

    def test_parses_key_value_pairs(self):
        self.assertEqual(
            cli._parse_custom_field_args(["crew=A", "bucket_count=12"]),
            {"crew": "A", "bucket_count": "12"},
        )

    def test_malformed_pair_raises(self):
        with self.assertRaises(SystemExit):
            cli._parse_custom_field_args(["no-equals-sign"])


class TestMoveTaskToBucket(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_dynalist_fixture(clients_root)

        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)

        self.mock_move = patch.object(DynalistClient, "move_node").start()
        self.addCleanup(patch.stopall)

    def test_moves_to_the_front_of_the_named_bucket(self):
        cli.move_task_to_bucket("jems", "jems", "t1", "Doing")
        self.mock_move.assert_called_once_with("fake-file-id", "t1", "doing", index=0)

    def test_moves_to_nested_bucket_with_dynamic_count_suffix(self):
        nested_doc = {"nodes": [
            {"id": "root", "content": "Root", "children": ["sort"]},
            {"id": "sort", "content": "To Sort", "children": ["spam"]},
            {"id": "spam", "content": "To Spam (0)", "children": []},
        ]}
        with patch.object(DynalistClient, "read_doc", return_value=nested_doc):
            cli.move_task_to_bucket("jems", "jems", "t1", ["To Sort", "To Spam"])
        self.mock_move.assert_called_once_with("fake-file-id", "t1", "spam", index=0)

    def test_unknown_bucket_raises_before_touching_the_client(self):
        with self.assertRaises(SystemExit):
            cli.move_task_to_bucket("jems", "jems", "t1", "Nope")
        self.mock_move.assert_not_called()


class TestAddTaskWithTaskIds(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", self.clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)

        insert_patcher = patch.object(DynalistClient, "insert_node", return_value="new1")
        self.mock_insert = insert_patcher.start()
        self.addCleanup(insert_patcher.stop)

    def _tasks_json(self):
        with open(self.clients_root / "jems" / "tasks.json", encoding="utf-8") as f:
            return json.load(f)

    def test_persisted_next_id_is_used_and_incremented(self):
        _write_dynalist_fixture(self.clients_root, task_ids={"enabled": True, "next_id": 42})
        cli.add_task("jems", "jems", "Write the engine")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "#42 Write the engine")
        self.assertEqual(self._tasks_json()["contexts"]["jems"]["task_ids"]["next_id"], 43)

    def test_subtask_is_never_numbered(self):
        _write_dynalist_fixture(self.clients_root, task_ids={"enabled": True, "next_id": 42})
        cli.add_task("jems", "jems", "A subtask", parent="t1")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "A subtask")
        # counter untouched - no id was assigned
        self.assertEqual(self._tasks_json()["contexts"]["jems"]["task_ids"]["next_id"], 42)

    def test_disabled_context_gets_no_id_and_writes_nothing_back(self):
        _write_dynalist_fixture(self.clients_root, task_ids={"enabled": False, "next_id": 42})
        before = self._tasks_json()
        cli.add_task("jems", "jems", "Write the engine")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "Write the engine")
        self.assertEqual(self._tasks_json(), before)

    def test_next_id_none_seeds_from_a_scan_first(self):
        # doc's own existing task ("Existing task") has no id, so the seed starts at 1
        _write_dynalist_fixture(self.clients_root, task_ids={"enabled": True, "next_id": None})
        cli.add_task("jems", "jems", "Write the engine")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "#1 Write the engine")
        self.assertEqual(self._tasks_json()["contexts"]["jems"]["task_ids"]["next_id"], 2)

    def test_context_without_task_ids_key_at_all_is_unaffected(self):
        _write_dynalist_fixture(self.clients_root)  # no task_ids key - matches every pre-existing context
        cli.add_task("jems", "jems", "Write the engine")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "Write the engine")


class TestSweepContextTaskIds(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", self.clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        doc = {
            "nodes": [
                {"id": "root", "content": "Root", "children": ["doing"]},
                {"id": "doing", "content": "Doing", "children": ["t1"]},
                {"id": "t1", "content": "Unnumbered task", "checked": False, "children": []},
            ]
        }
        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=doc)
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)
        patch.object(DynalistClient, "insert_node", return_value="new1").start()
        self.addCleanup(patch.stopall)
        self.mock_edit = patch.object(DynalistClient, "edit_node").start()

    def _tasks_json(self):
        with open(self.clients_root / "jems" / "tasks.json", encoding="utf-8") as f:
            return json.load(f)

    def test_commit_assigns_id_and_persists_next_id(self):
        _write_dynalist_fixture(
            self.clients_root, buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
            task_ids={"enabled": True, "next_id": 7},
        )
        cli.sweep_context("jems", "jems", commit=True)
        self.mock_edit.assert_any_call("fake-file-id", "t1", content="#7 Unnumbered task")
        self.assertEqual(self._tasks_json()["contexts"]["jems"]["task_ids"]["next_id"], 8)

    def test_dry_run_does_not_persist(self):
        _write_dynalist_fixture(
            self.clients_root, buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
            task_ids={"enabled": True, "next_id": 7},
        )
        before = self._tasks_json()
        cli.sweep_context("jems", "jems", commit=False)
        self.assertEqual(self._tasks_json(), before)

    def test_disabled_context_is_unaffected(self):
        _write_dynalist_fixture(
            self.clients_root, buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
            task_ids={"enabled": False, "next_id": 7},
        )
        before = self._tasks_json()
        cli.sweep_context("jems", "jems", commit=True)
        self.assertEqual(self._tasks_json(), before)

    def test_sweep_passes_context_checkbox_settings_to_engine(self):
        _write_dynalist_fixture(
            self.clients_root,
            buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
            checkboxes={"parent_tasks": False, "child_steps": True},
        )
        with patch.object(cli.engine, "sweep", return_value={"task_ids_next": None}) as sweep:
            cli.sweep_context("jems", "jems")
        self.assertEqual(
            sweep.call_args.kwargs["checkboxes"],
            {"parent_tasks": False, "child_steps": True},
        )

    def test_context_movement_overrides_task_system(self):
        _write_dynalist_fixture(
            self.clients_root,
            buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
        )
        path = self.clients_root / "jems" / "tasks.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["contexts"]["jems"]["movement"] = {"done_items_go_to": "end"}
        _write_json(path, config)
        with patch.object(cli.engine, "sweep", return_value={"task_ids_next": None}) as sweep:
            cli.sweep_context("jems", "jems")
        movement = sweep.call_args.args[2]["movement"]
        self.assertEqual(movement["done_items_go_to"], "end")
        self.assertEqual(movement["active_items_go_to"], "start")
        self.assertIn("recurring_templates", movement)

    def test_sweep_runs_message_actions_with_same_commit_mode(self):
        _write_dynalist_fixture(
            self.clients_root,
            buckets=["Doing"],
            status_buckets={"doing": "Doing", "done": "Done"},
        )
        with patch.object(cli.engine, "sweep", return_value={}), patch(
            "message_actions.sweep_message_actions",
            return_value={"matched": 1, "completed": 1, "failed": 0},
        ) as sweep_actions:
            result = cli.sweep_context("jems", "jems", commit=True)
        sweep_actions.assert_called_once_with("jems", "jems", commit=True)
        self.assertEqual(result["message_actions"]["completed"], 1)


def _fake_doc_with_notes():
    """root -> doing -> task1 (note has a conv tag) -> step1 (note has a
    different tag), task2 (no note); done -> task3 (note has the same conv
    tag as task1, to confirm bucket-scoping excludes it)."""
    return {
        "nodes": [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["task1", "task2"]},
            {"id": "done", "content": "Done", "children": ["task3"]},
            {"id": "task1", "content": "Task one", "checkbox": True,
             "note": "See [link](https://x) [conv:abc123@2026-01-01T00:00:00Z]",
             "children": ["step1"]},
            {"id": "step1", "content": "Respond to request", "checkbox": True,
             "note": "[msg:xyz789]", "children": []},
            {"id": "task2", "content": "Task two", "checkbox": True, "note": "", "children": []},
            {"id": "task3", "content": "Task three", "checkbox": True,
             "note": "[conv:abc123@2026-01-01T00:00:00Z]", "children": []},
        ]
    }


class TestScanNotes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_dynalist_fixture(clients_root, buckets=["Doing", "Done"], new_item_bucket="Doing")
        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc_with_notes())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)

    def test_finds_match_on_task_itself(self):
        matches = cli.scan_notes("jems", "jems", r"\[conv:abc123@")
        ids = {(m.node_id, m.task_root_id) for m in matches}
        self.assertIn(("task1", "task1"), ids)
        self.assertIn(("task3", "task3"), ids)

    def test_match_on_nested_step_reports_enclosing_task_as_root(self):
        matches = cli.scan_notes("jems", "jems", r"\[msg:xyz789\]")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].node_id, "step1")
        self.assertEqual(matches[0].task_root_id, "task1")   # not step1 itself

    def test_bucket_scoping_excludes_other_buckets(self):
        matches = cli.scan_notes("jems", "jems", r"\[conv:abc123@", bucket="Doing")
        ids = {m.node_id for m in matches}
        self.assertIn("task1", ids)
        self.assertNotIn("task3", ids)   # under Done, out of scope

    def test_no_match_returns_empty_list(self):
        matches = cli.scan_notes("jems", "jems", r"\[conv:nope@")
        self.assertEqual(matches, [])

    def test_unknown_bucket_returns_empty_list(self):
        matches = cli.scan_notes("jems", "jems", r".", bucket="NoSuchBucket")
        self.assertEqual(matches, [])


class TestExtractMessageIds(unittest.TestCase):

    def test_finds_legacy_tag_form(self):
        self.assertEqual(cli.extract_message_ids("note [msg:AAMkAD123]"), {"AAMkAD123"})

    def test_finds_deeplink_form(self):
        text = "See https://outlook.office.com/mail/deeplink/read/AAMkAD456 for details"
        self.assertEqual(cli.extract_message_ids(text), {"AAMkAD456"})

    def test_finds_account_scoped_deeplink_form(self):
        """Real live bug this regex fixes: a note rewritten to the account-scoped shared-mailbox deeplink form must still match, not silently stop being recognized."""
        text = "https://outlook.office.com/mail/admin@example.com/deeplink/read/AAMkAD789"
        self.assertEqual(cli.extract_message_ids(text), {"AAMkAD789"})

    def test_finds_both_forms_in_one_note(self):
        text = "[msg:AAA] and https://outlook.office.com/mail/deeplink/read/BBB"
        self.assertEqual(cli.extract_message_ids(text), {"AAA", "BBB"})

    def test_no_ids_returns_empty_set(self):
        self.assertEqual(cli.extract_message_ids("just plain text"), set())

    def test_none_text_does_not_raise(self):
        self.assertEqual(cli.extract_message_ids(None), set())


class TestConversationTagFormatAndExtract(unittest.TestCase):
    def test_round_trips(self):
        tag = cli.format_conversation_tag("conv-1", "2026-09-25T00:00:00+00:00")
        self.assertEqual(tag, "conv:conv-1@2026-09-25T00:00:00+00:00")
        self.assertEqual(cli.extract_conversation_tag(f"[Reply thread](url#{tag})"),
                          ("conv-1", "2026-09-25T00:00:00+00:00"))

    def test_older_tag_with_no_timestamp_extracts_none_for_it(self):
        self.assertEqual(cli.extract_conversation_tag("conv:conv-1"), ("conv-1", None))

    def test_no_tag_returns_none(self):
        self.assertIsNone(cli.extract_conversation_tag("no tag here"))


class TestFormatMessageTag(unittest.TestCase):
    def test_matches_what_extract_message_ids_reads_back(self):
        tag = cli.format_message_tag("AAMkAD123")
        self.assertEqual(tag, "[msg:AAMkAD123]")
        self.assertEqual(cli.extract_message_ids(tag), {"AAMkAD123"})


class TestAllRecordedMessageIds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        _write_dynalist_fixture(clients_root, buckets=["Doing", "Done"], new_item_bucket="Doing")
        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patch.object(DynalistClient, "read_doc", return_value=_fake_doc_with_notes()).start()
        self.addCleanup(patch.stopall)

    def test_finds_message_ids_across_the_whole_document(self):
        """Deliberately whole-document, not bucket-scoped - a promoted/
        moved task keeps its own tag wherever it lands."""
        ids = cli.all_recorded_message_ids("jems", "jems")
        self.assertEqual(ids, {"xyz789"})


class TestConversationTaskMap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        _write_dynalist_fixture(clients_root, buckets=["Doing", "Done"], new_item_bucket="Doing")
        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patch.object(DynalistClient, "read_doc", return_value=_fake_doc_with_notes()).start()
        self.addCleanup(patch.stopall)

    def test_maps_conversation_id_to_task_root_for_given_buckets(self):
        result = cli.conversation_task_map("jems", "jems", ["Doing"])
        self.assertEqual(result, {"abc123": "task1"})

    def test_different_bucket_list_finds_a_different_task(self):
        """Generalizes what used to be two separate near-identical
        functions (open/done conversation map) - the CALLER decides which
        buckets mean what."""
        result = cli.conversation_task_map("jems", "jems", ["Done"])
        self.assertEqual(result, {"abc123": "task3"})

    def test_multiple_buckets_at_once(self):
        result = cli.conversation_task_map("jems", "jems", ["Doing", "Done"])
        # Same conversation id in both buckets - last one scanned wins,
        # same as the two-function version this replaces (documents the
        # behaviour rather than hiding it).
        self.assertIn(result["abc123"], ("task1", "task3"))

    def test_empty_bucket_name_is_skipped_not_an_error(self):
        result = cli.conversation_task_map("jems", "jems", ["Doing", ""])
        self.assertEqual(result, {"abc123": "task1"})


class TestUpdateTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_dynalist_fixture(clients_root, buckets=["Doing"], new_item_bucket="Doing")
        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc_with_notes())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)
        self.edit_patcher = patch.object(DynalistClient, "edit_node")
        self.mock_edit = self.edit_patcher.start()
        self.addCleanup(self.edit_patcher.stop)
        self.insert_patcher = patch.object(DynalistClient, "insert_node", return_value="new-step-1")
        self.mock_insert = self.insert_patcher.start()
        self.addCleanup(self.insert_patcher.stop)

    def test_append_note_concatenates_with_newline_when_note_exists(self):
        cli.update_task("jems", "jems", "task1", append_note="[conv:xyz@2026-01-02T00:00:00Z]")
        _, kwargs = self.mock_edit.call_args
        self.assertIn("See [link]", kwargs["note"])
        self.assertTrue(kwargs["note"].endswith("[conv:xyz@2026-01-02T00:00:00Z]"))
        self.assertIn("\n", kwargs["note"])

    def test_append_note_no_leading_newline_when_note_was_empty(self):
        cli.update_task("jems", "jems", "task2", append_note="first note")
        _, kwargs = self.mock_edit.call_args
        self.assertEqual(kwargs["note"], "first note")

    def test_insert_step_returns_new_id(self):
        new_id = cli.update_task("jems", "jems", "task1", insert_step="New step")
        self.assertEqual(new_id, "new-step-1")
        args, kwargs = self.mock_insert.call_args
        self.assertEqual(args[1], "task1")
        self.assertEqual(args[2], "New step")
        self.assertTrue(kwargs.get("checkbox", True))

    def test_insert_step_uses_child_checkbox_setting(self):
        _write_dynalist_fixture(
            cli.CLIENTS_ROOT,
            buckets=["Doing"],
            new_item_bucket="Doing",
            checkboxes={"parent_tasks": True, "child_steps": False},
        )
        cli.update_task("jems", "jems", "task1", insert_step="New step")
        self.assertFalse(self.mock_insert.call_args.kwargs["checkbox"])

    def test_set_color_and_mark_checked_together(self):
        cli.update_task("jems", "jems", "step1", set_color=4, mark_checked=True)
        calls = self.mock_edit.call_args_list
        self.assertTrue(any(c.kwargs.get("color") == 4 for c in calls))
        self.assertTrue(any(c.kwargs.get("checked") is True for c in calls))

    def test_unknown_node_for_append_note_raises(self):
        with self.assertRaises(SystemExit):
            cli.update_task("jems", "jems", "no-such-node", append_note="x")

    def test_unknown_context_raises(self):
        with self.assertRaises(SystemExit):
            cli.add_task("jems", "personal", "Something")

    def test_missing_file_id_env_raises(self):
        del os.environ["DYNALIST_JEMS_FILE_ID"]
        with self.assertRaises(SystemExit):
            cli.add_task("jems", "jems", "Something")

    def test_tag_with_no_matching_tag_set_still_appends_plain_text(self):
        cli.add_task("jems", "jems", "Task", tag="#unknown")
        args, _ = self.mock_insert.call_args
        self.assertEqual(args[2], "Task #unknown")

    def test_update_start_end_custom_fields_and_attachments(self):
        cli.update_task(
            "jems", "jems", "task2", start="2026-11-05T07:00:00", end="2026-11-05T15:00:00",
            custom_fields={"bucket_count": 12}, attachments=["files/hazard1.jpg"],
        )
        _, kwargs = self.mock_edit.call_args
        self.assertEqual(
            task_fields.split_structured_fields(kwargs["note"]),
            (None, "2026-11-05T07:00:00", "2026-11-05T15:00:00",
             {"bucket_count": "12"}, ["files/hazard1.jpg"], ""),
        )

    def test_update_start_only_preserves_existing_due_and_note(self):
        cli.update_task("jems", "jems", "task1", start="2026-11-05T07:00:00")
        _, kwargs = self.mock_edit.call_args
        due, start, end, custom, attachments, rest = task_fields.split_structured_fields(kwargs["note"])
        self.assertEqual(start, "2026-11-05T07:00:00")
        self.assertIsNone(end)
        self.assertIn("See [link]", rest)


class TestListTasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_dynalist_fixture(clients_root)

        env_patcher = patch.dict(
            os.environ, {"DYNALIST_JEMS_FILE_ID": "fake-file-id", "DYNALIST_TOKEN": "fake-token"}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        read_doc_patcher = patch.object(DynalistClient, "read_doc", return_value=_fake_doc())
        read_doc_patcher.start()
        self.addCleanup(read_doc_patcher.stop)

    def test_list_all_buckets_reports_not_found_for_missing_ones(self):
        with patch("builtins.print") as mock_print:
            cli.list_tasks("jems", "jems")
        printed = "\n".join(c.args[0] for c in mock_print.call_args_list)
        self.assertIn("=== Doing ===", printed)
        self.assertIn("[ ] Existing task", printed)
        self.assertIn("=== Automate (not found) ===", printed)

    def test_list_one_bucket(self):
        with patch("builtins.print") as mock_print:
            cli.list_tasks("jems", "jems", bucket="To Do")
        printed = "\n".join(c.args[0] for c in mock_print.call_args_list)
        self.assertIn("=== To Do ===", printed)


AUTOMATE_FIXTURE = (
    "# AUTOMATE.md\n"
    "\n"
    "## Inbox\n"
    "\n"
    "New, untriaged notes land here via `cli.py add`.\n"
    "\n"
    "- [ ] an existing note  \n"
    "  has its own note text about widgets\n"
    "\n"
    "## Live items\n"
    "\n"
    "### 1. orange Something\n"
    "\n"
    "Body text.\n"
)


class TestLocalMarkdownProviderDispatch(unittest.TestCase):
    """A second, real (non-Dynalist) connector context on the SAME client -
    proves cli.py's add/list dispatch on a context's own connector
    (resolved via jems.json) rather than assuming Dynalist, without
    mocking anything (a real temp markdown file stands in for AUTOMATE.md)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.automate_path = Path(self.tmp.name) / "AUTOMATE.md"
        self.automate_path.write_text(AUTOMATE_FIXTURE, encoding="utf-8")

        _write_json(clients_root / "jems" / "tasks.json", {
            "client": "jems",
            "task_system": "kanban",
            "contexts": {
                "automate": {
                    "buckets": ["Inbox", "Live items"],
                    "new_item_bucket": "Inbox",
                    "tag_sets": [],
                }
            },
        })
        _write_json(clients_root / "jems" / "jems.json", {
            "client": "jems",
            "tools": {"tasks": {"instances": {
                "automate": {"connector": "markdown", "file_path": str(self.automate_path)}
            }}},
        })

    def test_add_writes_into_the_real_markdown_file(self):
        cli.add_task("jems", "automate", "a fresh idea from the field")
        text = self.automate_path.read_text(encoding="utf-8")
        self.assertIn("a fresh idea from the field", text)
        # kanban.json's new_item position is "top" - lands above the existing note.
        self.assertLess(text.index("a fresh idea"), text.index("an existing note"))

    def test_list_reads_from_the_real_markdown_file(self):
        with patch("builtins.print") as mock_print:
            cli.list_tasks("jems", "automate", bucket="Inbox")
        printed = "\n".join(c.args[0] for c in mock_print.call_args_list)
        self.assertIn("=== Inbox ===", printed)
        self.assertIn("an existing note", printed)
        self.assertIn("has its own note text about widgets", printed)

    def test_relative_file_path_is_read_against_the_clients_root(self):
        board = Path(self.tmp.name) / "jems" / "board.md"
        board.write_text(AUTOMATE_FIXTURE, encoding="utf-8")
        _write_json(Path(self.tmp.name) / "jems" / "jems.json", {
            "client": "jems",
            "tools": {"tasks": {"instances": {
                "automate": {"connector": "markdown", "file_path": "jems/board.md"}
            }}},
        })
        cli.add_task("jems", "automate", "a relative-path idea")
        self.assertIn("a relative-path idea", board.read_text(encoding="utf-8"))
        self.assertNotIn("a relative-path idea", self.automate_path.read_text(encoding="utf-8"))

    def test_resolve_local_doc_ref_keeps_absolute_and_files_instance_paths(self):
        root = Path(self.tmp.name)
        resolve = cli.resolve_local_doc_ref
        self.assertEqual(resolve(MarkdownClient, "dev/tasks.md", {}, root), str(root / "dev" / "tasks.md"))
        self.assertEqual(resolve(MarkdownClient, "C:/jems-dev/dev/tasks.md", {}, root), "C:/jems-dev/dev/tasks.md")
        self.assertEqual(resolve(MarkdownClient, str(self.automate_path), {}, root), str(self.automate_path))
        self.assertEqual(resolve(MarkdownClient, "snap.md", {"files_instance": "local"}, root), "snap.md")
        self.assertEqual(resolve(object, "file-id", {}, root), "file-id")

    def test_add_with_due_and_priority_puts_priority_on_title_and_due_in_note(self):
        new_id = cli.add_task("jems", "automate", "Ship it", due="2026-09-17", priority="high")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        node = by_id[new_id]
        self.assertIn("Ship it ⏫", node.content)
        self.assertEqual(node.note, "\U0001F4C5 2026-09-17")
        self.assertEqual(new_id, "item::Inbox::0")

    def test_add_with_bad_due_date_raises(self):
        with self.assertRaises(ValueError):
            cli.add_task("jems", "automate", "Ship it", due="not-a-date")

    def test_add_with_parent_creates_a_subtask(self):
        cli.add_task("jems", "automate", "a subtask", parent="item::Inbox::0")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        parent = by_id["item::Inbox::0"]
        subtask_contents = [by_id[c].content for c in parent.children]
        self.assertTrue(any("a subtask" in c for c in subtask_contents))

    def test_add_with_unknown_parent_raises(self):
        with self.assertRaises(SystemExit):
            cli.add_task("jems", "automate", "x", parent="item::Inbox::99")

    def test_update_due_prepends_to_note_keeping_the_rest(self):
        cli.update_task("jems", "automate", "item::Inbox::0", due="2026-12-25")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        node = by_id["item::Inbox::0"]
        self.assertEqual(
            node.note, "\U0001F4C5 2026-12-25\n\nhas its own note text about widgets"
        )

        cli.update_task("jems", "automate", "item::Inbox::0", title="renamed note")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        node = by_id["item::Inbox::0"]
        self.assertEqual(node.content, "renamed note")
        # title/priority updates don't touch the note - the due date set above is untouched.
        self.assertIn("2026-12-25", node.note)

    def test_update_notes_replaces_wholesale_when_no_due_set(self):
        cli.update_task("jems", "automate", "item::Inbox::0", notes="brand new note text")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        self.assertEqual(by_id["item::Inbox::0"].note, "brand new note text")

    def test_update_notes_replaces_rest_but_keeps_due(self):
        cli.update_task("jems", "automate", "item::Inbox::0", due="2026-12-25")
        cli.update_task("jems", "automate", "item::Inbox::0", notes="brand new note text")
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        self.assertEqual(
            by_id["item::Inbox::0"].note, "\U0001F4C5 2026-12-25\n\nbrand new note text"
        )

    def test_update_check_marks_checked(self):
        cli.update_task("jems", "automate", "item::Inbox::0", mark_checked=True)
        doc = MarkdownClient().read_doc(str(self.automate_path))
        by_id = MarkdownClient.index_nodes(doc["nodes"])
        self.assertTrue(by_id["item::Inbox::0"].checked)

    def test_delete_removes_the_task(self):
        cli.delete_task("jems", "automate", "item::Inbox::0")
        text = self.automate_path.read_text(encoding="utf-8")
        self.assertNotIn("an existing note", text)

    def test_sweep_still_refuses_a_context_with_no_status_buckets(self):
        with self.assertRaises(SystemExit) as ctx:
            cli.sweep_context("jems", "automate")
        self.assertIn("status_buckets", str(ctx.exception))

    def test_scan_notes_works_against_markdown(self):
        matches = cli.scan_notes("jems", "automate", pattern="widgets")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].content, "an existing note")
        self.assertIn("widgets", matches[0].note)

        no_matches = cli.scan_notes("jems", "automate", pattern="nonexistent-pattern-xyz")
        self.assertEqual(no_matches, [])


class TestMarkdownFilesInstanceRoutesThroughHub(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", self.clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        _write_json(self.clients_root / "example" / "tasks.json", {
            "client": "example",
            "task_system": "kanban",
            "contexts": {
                "registrar_snapshot": {
                    "buckets": ["Inbox"],
                    "new_item_bucket": "Inbox",
                    "tag_sets": [],
                }
            },
        })
        _write_json(self.clients_root / "example" / "jems.json", {
            "client": "example",
            "tools": {
                "tasks": {"instances": {
                    "registrar_snapshot": {
                        "connector": "markdown",
                        "file_path": "registrar_tasks_snapshot.md",
                        "files_instance": "local",
                    }
                }},
            },
        })

    def test_add_reads_and_writes_through_the_hub_not_the_local_filesystem(self):
        initial = base64.b64encode(b"# registrar snapshot\n\n## Inbox\n\n").decode("ascii")
        written = {}

        def fake_request(client, caller, capability, input_data, route=None, **kwargs):
            self.assertEqual((client, caller, route), ("example", "tasks", "local"))
            if capability == "files.download_file":
                self.assertEqual(input_data, {"filename": "registrar_tasks_snapshot.md", "folder": ""})
                return {"content_base64": initial}
            self.assertEqual(capability, "files.upload_file")
            written.update(input_data)
            return {"path": "registrar_tasks_snapshot.md"}

        with patch("hub_files_provider.request_hub_capability", side_effect=fake_request):
            cli.add_task("example", "registrar_snapshot", "a fresh snapshot note")

        self.assertEqual(written["filename"], "registrar_tasks_snapshot.md")
        written_text = base64.b64decode(written["content_base64"]).decode("utf-8")
        self.assertIn("a fresh snapshot note", written_text)


class TestRunAuto(unittest.TestCase):
    """Real markdown file, no secrets needed - action_loader's own
    two gates and subprocess.run (the actual dispatch to another tool's
    CLI) are the only things mocked, since neither should ever touch a
    real process or a real action registry in an offline test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.doc_path = clients_root / "example" / "jems.md"
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("# Doc\n\n## Doing\n\n## Waiting\n", encoding="utf-8")

        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"jems": {
                "buckets": ["Doing", "Waiting"], "new_item_bucket": "Doing", "tag_sets": [],
                "status_buckets": {"doing": "Doing", "waiting": "Waiting", "done": "Done"},
            }},
        })
        _write_json(clients_root / "example" / "jems.json", {
            "client": "example",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })

        provider = MarkdownClient()
        task_id = provider.insert_node(str(self.doc_path), "section::Doing", "Withdraw member")
        self.step_id = provider.insert_node(
            str(self.doc_path), task_id, "Add the refund entry",
            note="[action:bookkeeping.create_refund_entry]", color=2,  # orange
        )

    def _step_color(self):
        provider = MarkdownClient()
        by_id = provider.index_nodes(provider.read_doc(str(self.doc_path))["nodes"])
        return by_id[self.step_id].color

    def test_dry_run_never_calls_subprocess_or_changes_color(self):
        with patch.object(cli.action_loader, "find_action", return_value={"cli_action": "create-refund"}), \
             patch.object(cli.action_loader, "is_allowlisted", return_value=True), \
             patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=False)
        mock_run.assert_not_called()
        self.assertEqual(result["invoked"], 0)
        self.assertEqual(self._step_color(), 2)  # still orange

    def test_not_vetted_is_skipped_without_subprocess(self):
        with patch.object(cli.action_loader, "find_action", return_value=None), \
             patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        mock_run.assert_not_called()
        self.assertEqual(result["skipped_not_vetted"], 1)
        self.assertEqual(result["invoked"], 0)

    def test_not_allowlisted_is_skipped_without_subprocess(self):
        with patch.object(cli.action_loader, "find_action", return_value={"cli_action": "create-refund"}), \
             patch.object(cli.action_loader, "is_allowlisted", return_value=False), \
             patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        mock_run.assert_not_called()
        self.assertEqual(result["skipped_not_allowlisted"], 1)
        self.assertEqual(result["invoked"], 0)

    def test_commit_dispatches_via_hub_cli_and_marks_step_green_on_success(self):
        fake_result = MagicMock(returncode=0)
        with patch.object(cli.action_loader, "find_action", return_value={"cli_action": "create-refund"}), \
             patch.object(cli.action_loader, "is_allowlisted", return_value=True), \
             patch("subprocess.run", return_value=fake_result) as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        self.assertEqual(result["invoked"], 1)
        args = mock_run.call_args[0][0]
        self.assertEqual(str(cli.HUB_CLI), args[1])
        self.assertEqual(args[2], "bookkeeping")
        self.assertEqual(args[3], "create-refund")
        self.assertIn("--source-task-id", args)
        self.assertIn("--commit", args)
        self.assertEqual(self._step_color(), 4)  # green (step_done_not_checked)

    def test_failed_dispatch_leaves_step_uncolored_green(self):
        fake_result = MagicMock(returncode=1)
        with patch.object(cli.action_loader, "find_action", return_value={"cli_action": "create-refund"}), \
             patch.object(cli.action_loader, "is_allowlisted", return_value=True), \
             patch("subprocess.run", return_value=fake_result):
            result = cli.run_auto("example", "jems", commit=True)
        self.assertEqual(result["invoked"], 0)
        self.assertEqual(self._step_color(), 2)  # still orange - not marked done


class TestRunAutoCommand(unittest.TestCase):
    """Orange steps with no [action:tool.name] tag - a "command" (non-empty note, run verbatim); an empty note is simply excluded by engine.find_auto_candidates."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.doc_path = clients_root / "example" / "jems.md"
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("# Doc\n\n## Doing\n\n## Waiting\n", encoding="utf-8")

        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"jems": {
                "buckets": ["Doing", "Waiting"], "new_item_bucket": "Doing", "tag_sets": [],
                "status_buckets": {"doing": "Doing", "waiting": "Waiting", "done": "Done"},
            }},
        })
        _write_json(clients_root / "example" / "jems.json", {
            "client": "example",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })

        self.provider = MarkdownClient()
        self.task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Migrate to jems")

    def _step_color(self, step_id):
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        return by_id[step_id].color

    def test_command_step_runs_note_verbatim_and_marks_green_on_success(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration code",
            note="python C:/dev/example/Migration/migrate_to_jems.py", color=2,  # orange
        )
        fake_result = MagicMock(returncode=0)
        with patch("subprocess.run", return_value=fake_result) as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        mock_run.assert_called_once_with(
            "python C:/dev/example/Migration/migrate_to_jems.py", shell=True,
        )
        self.assertEqual(result["invoked"], 1)
        self.assertEqual(self._step_color(step_id), 4)  # green

    def test_command_step_dry_run_never_calls_subprocess(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration code",
            note="python C:/dev/example/Migration/migrate_to_jems.py", color=2,
        )
        with patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=False)
        mock_run.assert_not_called()
        self.assertEqual(result["invoked"], 0)
        self.assertEqual(self._step_color(step_id), 2)  # still orange

    def test_failed_command_leaves_step_uncolored_green(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration code",
            note="python C:/dev/example/Migration/migrate_to_jems.py", color=2,
        )
        fake_result = MagicMock(returncode=1)
        with patch("subprocess.run", return_value=fake_result):
            result = cli.run_auto("example", "jems", commit=True)
        self.assertEqual(result["invoked"], 0)
        self.assertEqual(self._step_color(step_id), 2)  # still orange - not marked done

    def test_empty_note_auto_step_is_excluded_and_left_untouched(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Decide how to split this", color=2,  # orange, no note
        )
        with patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        mock_run.assert_not_called()
        self.assertEqual(result, {"invoked": 0, "skipped_not_vetted": 0, "skipped_not_allowlisted": 0})
        self.assertEqual(self._step_color(step_id), 2)  # untouched

    def test_non_current_auto_step_is_not_run(self):
        self.provider.insert_node(str(self.doc_path), self.task_id, "First step, not done")
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Second step", note="python later.py", color=2,
        )
        with patch("subprocess.run") as mock_run:
            result = cli.run_auto("example", "jems", commit=True)
        mock_run.assert_not_called()
        self.assertEqual(result["invoked"], 0)
        self.assertEqual(self._step_color(step_id), 2)  # untouched, not its turn yet


class TestTranslateAuto(unittest.TestCase):
    """Phase C's write half - real IO against a markdown doc, same
    setUp shape as TestRunAutoCommand above. Only
    engine.command_template_loader.render_command_template is mocked -
    everything else (parsing, note-append, dry-run gating) is real."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.doc_path = clients_root / "example" / "jems.md"
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("# Doc\n\n## Doing\n\n## Waiting\n", encoding="utf-8")

        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"jems": {
                "buckets": ["Doing", "Waiting"], "new_item_bucket": "Doing", "tag_sets": [],
                "status_buckets": {"doing": "Doing", "waiting": "Waiting", "done": "Done"},
            }},
        })
        _write_json(clients_root / "example" / "jems.json", {
            "client": "example",
            "platform": "python-powershell",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })

        self.provider = MarkdownClient()
        self.task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Migrate to jems")

    def _step_note(self, step_id):
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        return by_id[step_id].note

    def test_translates_and_appends_note_line_on_commit(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration", note="#tasks migrate-example", color=2,
        )
        with patch.object(cli.engine.command_template_loader, "render_command_template",
                           return_value="python C:/dev/example/Migration/migrate_to_jems.py") as mock_render:
            result = cli.translate_auto("example", "jems", commit=True)
        mock_render.assert_called_once_with("tasks", "migrate-example", "python-powershell", {})
        self.assertEqual(result["translated"], 1)
        self.assertEqual(
            self._step_note(step_id),
            "#tasks migrate-example\n\npython C:/dev/example/Migration/migrate_to_jems.py",
        )

    def test_dry_run_never_writes(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration", note="#tasks migrate-example", color=2,
        )
        with patch.object(cli.engine.command_template_loader, "render_command_template",
                           return_value="python x.py"):
            result = cli.translate_auto("example", "jems", commit=False)
        self.assertEqual(result["translated"], 1)
        self.assertEqual(self._step_note(step_id), "#tasks migrate-example")  # unchanged

    def test_hand_written_literal_command_is_untouched(self):
        step_id = self.provider.insert_node(
            str(self.doc_path), self.task_id, "Run the migration code",
            note="python C:/dev/example/Migration/migrate_to_jems.py", color=2,
        )
        result = cli.translate_auto("example", "jems", commit=True)
        self.assertEqual(result, {"translated": 0, "no_template": 0, "already_translated": 0})
        self.assertEqual(self._step_note(step_id), "python C:/dev/example/Migration/migrate_to_jems.py")

    def test_missing_platform_raises(self):
        _write_json(Path(self.tmp.name) / "example" / "jems.json", {
            "client": "example",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })
        with self.assertRaises(SystemExit):
            cli.translate_auto("example", "jems", commit=True)


class TestSessionSweep(unittest.TestCase):
    """Read-only #ai-tag finder, exposed via cli.py's own session-sweep
    verb - real IO against a markdown doc, same setUp shape as
    TestRunAutoCommand above."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.doc_path = clients_root / "example" / "jems.md"
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("# Doc\n\n## Inbox\n\n## Doing\n\n## Waiting\n", encoding="utf-8")

        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"jems": {
                "buckets": ["Inbox", "Doing", "Waiting"], "new_item_bucket": "Doing", "tag_sets": [],
                "status_buckets": {"doing": "Doing", "waiting": "Waiting", "done": "Done"},
            }},
        })
        _write_json(clients_root / "example" / "jems.json", {
            "client": "example",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })
        self.provider = MarkdownClient()

    def test_finds_ai_tagged_task_in_inbox(self):
        self.provider.insert_node(str(self.doc_path), "section::Inbox", "Surface conventions per session #jems #agent")
        matches = cli.session_sweep("example", "jems")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["bucket"], "Inbox")
        self.assertEqual(matches[0]["matched_on"], "task")

    def test_no_tag_returns_empty(self):
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Plain task, nothing to see")
        matches = cli.session_sweep("example", "jems")
        self.assertEqual(matches, [])

    def test_never_writes(self):
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Task #agent")
        with patch.object(MarkdownClient, "edit_node") as mock_edit:
            cli.session_sweep("example", "jems")
        mock_edit.assert_not_called()

    def _set_session_tags(self, client_tag=None, context_tag=None):
        tasks_path = cli.CLIENTS_ROOT / "example" / "tasks.json"
        config = json.loads(tasks_path.read_text(encoding="utf-8"))
        if client_tag is not None:
            config["session_tag"] = client_tag
        if context_tag is not None:
            config["contexts"]["jems"]["session_tag"] = context_tag
        _write_json(tasks_path, config)

    def test_client_session_tag_replaces_default(self):
        self._set_session_tags(client_tag="#bot")
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Review wording #agent")
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Check board #bot")
        matches = cli.session_sweep("example", "jems")
        self.assertEqual([m["task_content"] for m in matches], ["Check board #bot"])

    def test_default_ignores_ai_tool_tag(self):
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Add the completion capability #ai")
        self.assertEqual(cli.session_sweep("example", "jems"), [])

    def test_context_session_tag_wins_over_client(self):
        self._set_session_tags(client_tag="#review", context_tag="#bot")
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Review wording #agent")
        self.provider.insert_node(str(self.doc_path), "section::Doing", "Check board #bot")
        matches = cli.session_sweep("example", "jems")
        self.assertEqual([m["task_content"] for m in matches], ["Check board #bot"])

    def test_invalid_session_tag_exits(self):
        self._set_session_tags(client_tag="agent")
        with self.assertRaises(SystemExit):
            cli.session_sweep("example", "jems")

    def test_path_filters_by_task_name(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Plan connector work",
        )
        self.provider.insert_node(str(self.doc_path), task_id, "Review conventions #agent")
        matches = cli.session_sweep("example", "jems", path="Plan connector work > Review conventions #agent")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["task_id"], task_id)

    def test_path_filters_by_provider_id(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Plan connector work")
        self.provider.insert_node(str(self.doc_path), task_id, "Review conventions #agent")
        matches = cli.session_sweep("example", "jems", path=f"{task_id}")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["task_id"], task_id)

    def test_path_filters_nested_subtasks(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Plan connector work")
        code_id = self.provider.insert_node(str(self.doc_path), task_id, "Code")
        review_id = self.provider.insert_node(str(self.doc_path), code_id, "#1 Review conventions #agent")
        matches = cli.session_sweep("example", "jems", path="Plan connector work > Code > #1")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["task_id"], task_id)
        self.assertEqual(matches[0]["step_id"], review_id)

    def test_path_treated_as_ai_when_not_tagged(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Plan connector work")
        code_id = self.provider.insert_node(str(self.doc_path), task_id, "Code")
        review_id = self.provider.insert_node(str(self.doc_path), code_id, "#1 Review conventions")
        matches = cli.session_sweep("example", "jems", path="Plan connector work > Code > #1")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["task_id"], task_id)
        self.assertEqual(matches[0]["step_id"], review_id)

    def test_path_uses_numbered_child_order(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Plan connector work")
        code_id = self.provider.insert_node(str(self.doc_path), task_id, "Code")
        first_id = self.provider.insert_node(str(self.doc_path), code_id, "First review")
        second_id = self.provider.insert_node(str(self.doc_path), code_id, "Second review")
        matches = cli.session_sweep("example", "jems", path="Plan connector work > Code > #2")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["step_id"], second_id)
        self.assertEqual(matches[0]["step_content"], "Second review")
        self.assertEqual(matches[0]["matched_on"], "step")

    def test_ai_response_adds_note_and_leaves_target_open(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Review conventions #agent",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, note="Conventions are documented.", commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: In Progress - Conventions are documented.")

    def test_ai_response_adds_subtasks_and_leaves_target_open(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Break this down #agent",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, subtasks=["First step", "Second step"], commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual([by_id[c].content for c in by_id[task_id].children], ["First step", "Second step"])

    def test_markdown_rejects_uncheckable_child_steps_before_writing(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Break this down #agent",
        )
        config_path = cli.CLIENTS_ROOT / "example" / "tasks.json"
        config = cli._load_json(config_path)
        config["contexts"]["jems"]["checkboxes"] = {
            "parent_tasks": True, "child_steps": False,
        }
        _write_json(config_path, config)
        candidate = cli.session_sweep("example", "jems")[0]
        with self.assertRaisesRegex(SystemExit, "cannot represent child steps"):
            cli.apply_ai_response(
                "example", "jems", candidate, subtasks=["A plain child"], commit=True,
            )
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id[task_id].children, [])

    def test_ai_subtasks_are_inserted_at_the_beginning_in_order(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Break this down #agent",
        )
        self.provider.insert_node(
            str(self.doc_path), task_id, "Existing child",
            note="AI: Completed - Already handled.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        cli.apply_ai_response(
            "example", "jems", candidate, subtasks=["First new step", "Second new step"], commit=True,
        )
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(
            [by_id[c].content for c in by_id[task_id].children],
            ["First new step", "Second new step", "Existing child"],
        )

    def test_ai_note_is_prefixed_before_existing_note(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Update me #agent", note="Prior context.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        cli.apply_ai_response("example", "jems", candidate, note="AI: Completed - Done.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id[task_id].note, "AI: Completed - Done.\n\nPrior context.")

    def test_ai_note_lands_after_the_due_date_line(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Due soon #agent",
            note="\U0001F4C5 2026-11-20\n\nPrior context.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        cli.apply_ai_response("example", "jems", candidate, note="AI: In Progress - Looking.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        note = by_id[task_id].note
        self.assertEqual(note, "\U0001F4C5 2026-11-20\n\nAI: In Progress - Looking.\n\nPrior context.")
        self.assertEqual(task_fields.split_due_from_note(note)[0], "2026-11-20")

    def test_ai_note_is_signed_with_the_context_signature(self):
        config_path = cli.CLIENTS_ROOT / "example" / "tasks.json"
        config = cli._load_json(config_path)
        config["contexts"]["jems"]["ai_signature"] = "Example Agent"
        _write_json(config_path, config)
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Sign me #agent")
        candidate = cli.session_sweep("example", "jems")[0]
        cli.apply_ai_response("example", "jems", candidate, note="Checked.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id[task_id].note, "AI: In Progress - Checked. \u2014 Example Agent")

    def test_environment_signature_overrides_the_context_signature(self):
        config_path = cli.CLIENTS_ROOT / "example" / "tasks.json"
        config = cli._load_json(config_path)
        config["contexts"]["jems"]["ai_signature"] = "Example Agent"
        _write_json(config_path, config)
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Sign me #agent")
        candidate = cli.session_sweep("example", "jems")[0]
        with patch.dict(os.environ, {"JEMS_AI_SIGNATURE": "Other Agent"}):
            cli.apply_ai_response("example", "jems", candidate, note="Checked.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id[task_id].note, "AI: In Progress - Checked. \u2014 Other Agent")

    def test_blocked_parent_after_due_date_resumes_in_progress(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Waiting on answer #agent",
            note="\U0001F4C5 2026-11-20\n\nAI: Blocked - Need an answer.",
        )
        self.provider.insert_node(str(self.doc_path), task_id, "Answer the question")
        candidate = cli.session_sweep("example", "jems")[0]
        cli.apply_ai_response("example", "jems", candidate, note="Answered.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(
            by_id[task_id].note, "\U0001F4C5 2026-11-20\n\nAI: In Progress - Need an answer.",
        )

    def test_existing_ai_note_without_incomplete_children_is_checked(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Already handled #agent", note="AI: Completed - Done.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        result = cli.apply_ai_response("example", "jems", candidate, commit=True)
        self.assertEqual(result["action"], "checked")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertTrue(by_id[task_id].checked)

    def test_note_on_completed_leaf_is_written_not_discarded(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Wrongly completed #agent", note="AI: Completed - Done.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, note="AI: Blocked - Live check failed.", commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(
            by_id[task_id].note, "AI: Blocked - Live check failed.\n\nAI: Completed - Done.",
        )

    def test_note_on_checked_target_fails_without_writing(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Closed #agent", note="AI: Completed - Done.",
        )
        candidate = cli.session_sweep("example", "jems")[0]
        self.provider.edit_node(str(self.doc_path), task_id, checked=True)
        before = self.doc_path.read_text(encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "NOT written"):
            cli.apply_ai_response("example", "jems", candidate, note="AI: Blocked - Late.", commit=True)
        self.assertEqual(self.doc_path.read_text(encoding="utf-8"), before)

    def _note_on(self, path, note="AI: Blocked - New finding."):
        candidate = cli.session_sweep("example", "jems", path=path)[0]
        result = cli.apply_ai_response("example", "jems", candidate, note=note, commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        return result, by_id

    def test_explicit_note_on_completed_leaf_without_children_is_written(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Done leaf #agent", note="AI: Completed - Done.",
        )
        result, by_id = self._note_on("Done leaf #agent")
        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["node_id"], task_id)
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: Blocked - New finding.\n\nAI: Completed - Done.")

    def test_explicit_note_on_completed_task_with_open_child_is_written(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Done branch #agent", note="AI: Completed - Done.",
        )
        child_id = self.provider.insert_node(str(self.doc_path), task_id, "Stale open child")
        result, by_id = self._note_on("Done branch #agent")
        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["node_id"], task_id)
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: Blocked - New finding.\n\nAI: Completed - Done.")
        self.assertEqual(by_id[child_id].note, "")
        self.assertFalse(by_id[child_id].checked)

    def test_explicit_note_on_completed_task_with_closed_children_is_written(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Done parent #agent", note="AI: Completed - Done.",
        )
        child_id = self.provider.insert_node(str(self.doc_path), task_id, "Closed child")
        self.provider.edit_node(str(self.doc_path), child_id, checked=True)
        result, by_id = self._note_on("Done parent #agent")
        self.assertEqual(result["action"], "updated")
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: Blocked - New finding.\n\nAI: Completed - Done.")

    def test_explicit_note_on_open_parent_of_completed_steps_is_written(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Open parent #agent")
        child_id = self.provider.insert_node(
            str(self.doc_path), task_id, "Done step", note="AI: Completed - Done.",
        )
        result, by_id = self._note_on("Open parent #agent", note="AI: Completed - All steps done.")
        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["node_id"], task_id)
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: Completed - All steps done.")
        self.assertTrue(by_id[child_id].checked)

    def test_explicit_note_on_incomplete_leaf_is_written(self):
        task_id = self.provider.insert_node(str(self.doc_path), "section::Doing", "Open leaf #agent")
        result, by_id = self._note_on("Open leaf #agent")
        self.assertEqual(result["action"], "updated")
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(by_id[task_id].note, "AI: Blocked - New finding.")

    def test_existing_ai_note_with_incomplete_child_stays_open(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Continue work #agent", note="AI: In progress - Started.",
        )
        self.provider.insert_node(str(self.doc_path), task_id, "Still incomplete")
        candidate = cli.session_sweep("example", "jems")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, note="More detail.", commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)

    def test_response_traverses_to_first_incomplete_leaf(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Parent #agent", note="AI: In Progress - Parent handled.",
        )
        child_id = self.provider.insert_node(
            str(self.doc_path), task_id, "Child #agent", note="AI: In Progress - Child handled.",
        )
        leaf_id = self.provider.insert_node(str(self.doc_path), child_id, "Next leaf")
        candidate = cli.session_sweep("example", "jems", path="Parent #agent")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, note="AI: Leaf response.", commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)
        self.assertFalse(by_id[child_id].checked)
        self.assertEqual(by_id[leaf_id].note, "AI: In Progress - Leaf response.")
        self.assertFalse(by_id[leaf_id].checked)

    def test_completed_branch_is_not_traversed_when_child_is_incomplete(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Completed branch #agent",
            note="AI: Completed - Branch handled.",
        )
        child_id = self.provider.insert_node(str(self.doc_path), task_id, "Stale incomplete child")
        candidate = cli.session_sweep("example", "jems", path="Completed branch #agent")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate, note="Goes on the branch.", commit=True,
        )
        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["node_id"], task_id)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(
            by_id[task_id].note, "AI: In Progress - Goes on the branch.\n\nAI: Completed - Branch handled.",
        )
        self.assertEqual(by_id[child_id].note, "")

    def test_completed_branch_counts_as_resolved_despite_stale_descendant(self):
        branch = type("Node", (), {
            "checked": False,
            "note": "AI: Completed - Branch handled.",
            "children": ["stale-child"],
        })()
        stale_child = type("Node", (), {
            "checked": False,
            "note": "",
            "children": [],
        })()
        by_id = {"branch": branch, "stale-child": stale_child}
        self.assertTrue(cli._ai_completed(branch, by_id))

    def test_response_unblocks_blocked_ancestor_and_clears_yellow(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Blocked parent #agent",
            note="AI: Blocked - Waiting for developer.",
            color=3,
        )
        leaf_id = self.provider.insert_node(str(self.doc_path), task_id, "Developer response")
        candidate = {
            "task_id": task_id,
            "task_content": "Blocked parent #agent",
            "matched_on": "task",
        }
        cli.apply_ai_response("example", "jems", candidate, note="AI: In Progress - Resuming.", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id[task_id].note, "AI: In Progress - Waiting for developer.")
        self.assertEqual(by_id[task_id].color, 0)
        self.assertEqual(by_id[leaf_id].note, "AI: In Progress - Resuming.")

    @staticmethod
    def _colour_tree(*specs):
        """Fake nodes from (id, children, note, color) tuples, plus an edit log."""
        by_id = {
            node_id: type("Node", (), {
                "id": node_id, "children": children, "note": note,
                "color": color, "checked": False,
            })()
            for node_id, children, note, color in specs
        }
        edited = []
        provider = type("Provider", (), {
            "edit_node": lambda _, doc_ref, node_id, **kwargs: edited.append((node_id, kwargs)),
        })()
        return by_id, provider, edited

    def test_ai_yellow_stops_before_bucket_and_root(self):
        by_id, provider, edited = self._colour_tree(
            ("root", ["bucket"], "", 0),
            ("bucket", ["task"], "", 0),
            ("task", ["step"], "", 0),
            ("step", [], "AI: Blocked - waiting", 0),
        )
        cli._refresh_ai_colours(provider, "doc", by_id, 3, "step", note_written=True)
        self.assertEqual(edited, [("step", {"color": 3}), ("task", {"color": 3})])

    def test_ai_yellow_marks_every_task_ancestor_of_blocked_leaf(self):
        by_id, provider, edited = self._colour_tree(
            ("root", ["bucket"], "", 0),
            ("bucket", ["task"], "", 0),
            ("task", ["step"], "", 0),
            ("step", ["leaf"], "", 0),
            ("leaf", [], "AI: Blocked - waiting", 0),
        )
        cli._refresh_ai_colours(provider, "doc", by_id, 3, "leaf", note_written=True)
        self.assertIn(("task", {"color": 3}), edited)
        self.assertIn(("step", {"color": 3}), edited)
        self.assertIn(("leaf", {"color": 3}), edited)
        self.assertNotIn("bucket", [node_id for node_id, _ in edited])
        self.assertNotIn("root", [node_id for node_id, _ in edited])

    def test_ai_yellow_keeps_ancestor_blocked_by_another_yellow_step(self):
        by_id, provider, edited = self._colour_tree(
            ("root", ["bucket"], "", 0),
            ("bucket", ["task"], "", 0),
            ("task", ["target", "other"], "", 3),
            ("target", [], "AI: In Progress - resumed", 3),
            ("other", [], "", 3),
        )
        cli._refresh_ai_colours(
            provider, "doc", by_id, 3, "target", note_written=True, unblocked_ids={"target"},
        )
        self.assertEqual(edited, [("target", {"color": 0})])

    def test_note_changes_only_the_target_items_colour(self):
        """Repro: a note on one task cleared human yellow from unrelated To Do
        items and added yellow to a checked Done item with an old AI: Blocked
        note. Invented board; only the target's chain may change colour."""
        self.doc_path.write_text(
            "# Doc\n\n"
            "## Inbox\n\n"
            "## Doing (1)\n\n"
            "- [ ] Draft the harbour walkthrough #agent\n\n"
            "## Waiting\n\n"
            "## To Do (2)\n\n"
            "- [ ] \U0001f7e1 Reset the sample site's database for the open day #tables\n"
            "  Assigned: AB\n\n"
            "- [ ] \U0001f7e1 Turn on compression where the open day runs #webapp\n"
            "  Assigned: AB\n"
            "  AI: Decided by Example for AB: switching it on needs a host. \u2014 Example/AB\n\n"
            "## Done\n\n"
            "- [x] Decide the lantern carry calls #shift\n"
            "  AI: Blocked - Waiting on AB. \u2014 Example/AB\n"
            "  AI: Completed - Decided by AB. \u2014 Example/AB\n",
            encoding="utf-8",
        )
        before = self.doc_path.read_text(encoding="utf-8")
        candidate = cli.session_sweep("example", "jems", path="Draft the harbour walkthrough #agent")[0]
        cli.apply_ai_response("example", "jems", candidate, note="AI: In Progress - Outline drafted.", commit=True)
        after = self.doc_path.read_text(encoding="utf-8")
        # Everything from To Do on is byte-for-byte unchanged.
        self.assertEqual(before[before.index("## To Do"):], after[after.index("## To Do"):])
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id["item::To Do::0"].color, 3)
        self.assertEqual(by_id["item::To Do::1"].color, 3)
        self.assertEqual(by_id["item::Done::0"].color, 0)
        self.assertEqual(by_id["item::Doing::0"].color, 0)
        self.assertTrue(by_id["item::Doing::0"].note.startswith("AI: In Progress - Outline drafted."))

    def test_blocked_note_colours_target_and_ancestors_only(self):
        self.doc_path.write_text(
            "# Doc\n\n## Inbox\n\n## Doing\n\n"
            "- [ ] Plan the lantern rehearsal #agent\n"
            "    - [ ] Book the rehearsal room\n\n"
            "- [ ] \U0001f7e1 Confirm the guest list\n\n"
            "## Waiting\n",
            encoding="utf-8",
        )
        candidate = cli.session_sweep("example", "jems", path="Plan the lantern rehearsal #agent")[0]
        cli.apply_ai_response("example", "jems", candidate, note="AI: Blocked - Which room?", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertEqual(by_id["item::Doing::0"].color, 3)
        self.assertEqual(by_id["item::Doing::0.0"].color, 3)
        self.assertEqual(by_id["item::Doing::0.0"].note, "AI: Blocked - Which room?")
        self.assertEqual(by_id["item::Doing::1"].color, 3)

    def test_existing_ai_note_can_be_decomposed_before_completion(self):
        task_id = self.provider.insert_node(
            str(self.doc_path), "section::Doing", "Refactor connector #agent",
            note="AI: In progress - Existing investigation.",
        )
        candidate = cli.session_sweep("example", "jems", path="Refactor connector #agent")[0]
        result = cli.apply_ai_response(
            "example", "jems", candidate,
            subtasks=["Extract raw file operations #hub", "Move task grammar into #tasks"],
            commit=True,
        )
        self.assertEqual(result["action"], "updated")
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        self.assertFalse(by_id[task_id].checked)
        self.assertEqual(
            [by_id[c].content for c in by_id[task_id].children],
            ["Extract raw file operations #hub", "Move task grammar into #tasks"],
        )


class _CommentingProvider:
    """In-memory provider with comment support, standing in for a backend
    such as GitHub Issues. Only task nodes ("t*") take comments."""

    supports_non_checkbox_children = False
    supports_comments = True

    def __init__(self, nodes):
        self.nodes = {node["id"]: dict(node, comments=list(node.get("comments", []))) for node in nodes}
        self.posted = []
        self.edits = []

    def read_doc(self, doc_ref):
        return {"nodes": [dict(node, comments=list(node["comments"])) for node in self.nodes.values()]}

    @staticmethod
    def index_nodes(nodes_raw):
        from types import SimpleNamespace
        return {
            raw["id"]: SimpleNamespace(
                id=raw["id"], content=raw.get("content", ""), note=raw.get("note", ""),
                checked=raw.get("checked", False), color=raw.get("color", 0),
                children=list(raw.get("children", [])), comments=list(raw.get("comments", [])),
            )
            for raw in nodes_raw
        }

    def can_comment(self, node_id):
        return node_id.startswith("t")

    def add_comment(self, doc_ref, node_id, body):
        self.posted.append((node_id, body))
        self.nodes[node_id]["comments"].append(body)
        return str(len(self.posted))

    def edit_node(self, doc_ref, node_id, **kwargs):
        self.edits.append((node_id, kwargs))
        self.nodes[node_id].update(kwargs)


class TestAiResponsesAsComments(unittest.TestCase):
    """apply_ai_response on a provider that supports comments: the response
    is a signed comment, and the task note is left alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"board": {
                "buckets": ["Doing"], "new_item_bucket": "Doing", "tag_sets": [],
                "ai_signature": "Example Agent",
            }},
        })

    def _use(self, nodes):
        provider = _CommentingProvider(nodes)
        patcher = patch.object(
            cli, "_connector_for", return_value=(provider, _CommentingProvider, "example/tasks", {"yellow": 3}),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return provider

    @staticmethod
    def _doc(task_note="Body written by a person.", task_comments=(), children=(), extra=()):
        return [
            {"id": "root", "children": ["bucket"]},
            {"id": "bucket", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Review the plan #agent", "note": task_note,
             "children": list(children), "comments": list(task_comments)},
            *extra,
        ]

    def test_note_becomes_signed_comment_and_body_is_untouched(self):
        provider = self._use(self._doc())
        candidate = {"task_id": "t1", "task_content": "Review the plan #agent", "matched_on": "task"}
        result = cli.apply_ai_response("example", "board", candidate, note="Plan reviewed.", commit=True)
        self.assertEqual(result["action"], "updated")
        self.assertEqual(provider.posted, [("t1", "AI: In Progress - Plan reviewed.\n\n\u2014 Example Agent")])
        self.assertEqual(provider.nodes["t1"]["note"], "Body written by a person.")
        self.assertNotIn("note", {key for _, kwargs in provider.edits for key in kwargs})

    def test_sign_argument_overrides_context_signature(self):
        provider = self._use(self._doc())
        candidate = {"task_id": "t1", "task_content": "Review the plan #agent", "matched_on": "task"}
        cli.apply_ai_response(
            "example", "board", candidate, note="AI: Blocked - Need an answer.", commit=True, signature="Other",
        )
        self.assertEqual(provider.posted, [("t1", "AI: Blocked - Need an answer.\n\n\u2014 Other")])
        self.assertIn(("t1", {"color": 3}), provider.edits)

    def test_dry_run_posts_nothing(self):
        provider = self._use(self._doc())
        candidate = {"task_id": "t1", "task_content": "Review the plan #agent", "matched_on": "task"}
        cli.apply_ai_response("example", "board", candidate, note="Plan reviewed.", commit=False)
        self.assertEqual(provider.posted, [])

    def test_completed_comment_counts_as_completed(self):
        provider = self._use(self._doc(
            task_note="", task_comments=["AI: Completed - Done.\n\n\u2014 Example Agent", "AB: Looks good."],
        ))
        candidate = {"task_id": "t1", "task_content": "Review the plan #agent", "matched_on": "task"}
        result = cli.apply_ai_response("example", "board", candidate, commit=True)
        self.assertEqual(result["action"], "checked")
        self.assertIn(("t1", {"checked": True}), provider.edits)

    def test_newest_ai_comment_wins_over_note(self):
        node = _CommentingProvider.index_nodes([{
            "id": "t1", "note": "AI: Completed - Old body note.",
            "comments": ["AI: Completed - First.", "AI: Blocked - Reopened."],
        }])["t1"]
        self.assertEqual(cli._node_ai_status(node), "blocked")

    def test_non_commentable_leaf_keeps_note_behaviour(self):
        provider = self._use(self._doc(
            task_note="", task_comments=["AI: Blocked - Waiting.\n\n\u2014 Example Agent"], children=["c1"],
            extra=[{"id": "c1", "content": "Answer the question", "note": "", "children": []}],
        ))
        candidate = {"task_id": "t1", "task_content": "Review the plan #agent", "matched_on": "task"}
        cli.apply_ai_response("example", "board", candidate, note="Resuming.", commit=True)
        self.assertIn(("c1", {"note": "AI: In Progress - Resuming. \u2014 Example Agent"}), provider.edits)
        # The blocked parent's status lives in a comment, so it is resumed
        # with a new signed comment rather than a body edit.
        self.assertEqual(provider.posted, [("t1", "AI: In Progress - Waiting.\n\n\u2014 Example Agent")])


class TestTemplateCLI(unittest.TestCase):
    """Phase C6's CLI surface - real IO against a markdown doc AND
    a real temp task_templates/ JSON folder. Both cli.CLIENTS_ROOT and
    cli.template_store.CLIENTS_ROOT need patching - template_store.py
    keeps its own constant, separate from cli.py's."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clients_root = Path(self.tmp.name)
        cli_patcher = patch.object(cli, "CLIENTS_ROOT", clients_root)
        store_patcher = patch.object(cli.template_store, "CLIENTS_ROOT", clients_root)
        cli_patcher.start()
        store_patcher.start()
        self.addCleanup(cli_patcher.stop)
        self.addCleanup(store_patcher.stop)

        self.doc_path = clients_root / "example" / "jems.md"
        self.doc_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc_path.write_text("# Doc\n\n## Doing\n\n", encoding="utf-8")

        _write_json(clients_root / "example" / "tasks.json", {
            "client": "example", "task_system": "kanban",
            "contexts": {"jems": {
                "buckets": ["Doing"], "new_item_bucket": "Doing", "tag_sets": [],
                "status_buckets": {"doing": "Doing", "waiting": "Doing", "done": "Doing"},
            }},
        })
        _write_json(clients_root / "example" / "jems.json", {
            "client": "example",
            "tools": {"tasks": {"instances": {
                "jems": {"connector": "markdown", "file_path": str(self.doc_path)},
            }}},
        })
        self.provider = MarkdownClient()
        self.template = {
            "title": "Process withdrawal #register", "note": "",
            "children": [
                {"title": "Confirm with member", "note": ""},
                {"title": "Add the refund entry", "note": "[action:bookkeeping.create_refund_entry]"},
            ],
        }

    def test_list_empty_when_none_saved(self):
        self.assertEqual(cli.list_templates("example"), [])

    def test_list_returns_saved_ids(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        self.assertEqual(cli.list_templates("example"), ["withdrawal"])

    def test_show_returns_raw_definition(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        self.assertEqual(cli.show_template("example", "withdrawal"), self.template)

    def test_instantiate_dry_run_never_writes(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        with patch.object(MarkdownClient, "insert_node") as mock_insert:
            result = cli.instantiate_template("example", "jems", "withdrawal", "Doing", commit=False)
        mock_insert.assert_not_called()
        self.assertIsNone(result)

    def test_instantiate_commit_creates_real_nodes(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        new_id = cli.instantiate_template("example", "jems", "withdrawal", "Doing", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        new_task = by_id[new_id]
        self.assertEqual(new_task.content, "Process withdrawal #register")
        self.assertEqual(len(new_task.children), 2)
        self.assertEqual(by_id[new_task.children[0]].content, "Confirm with member")
        self.assertEqual(by_id[new_task.children[1]].note, "[action:bookkeeping.create_refund_entry]")

    def test_instantiate_applies_context_checkbox_settings(self):
        config_path = cli.CLIENTS_ROOT / "example" / "tasks.json"
        config = cli._load_json(config_path)
        config["contexts"]["jems"]["checkboxes"] = {
            "parent_tasks": False, "child_steps": True,
        }
        _write_json(config_path, config)
        cli.template_store.save_template("example", "withdrawal", self.template)
        new_id = cli.instantiate_template("example", "jems", "withdrawal", "Doing", commit=True)
        by_id = self.provider.index_nodes(self.provider.read_doc(str(self.doc_path))["nodes"])
        new_task = by_id[new_id]
        self.assertFalse(new_task.checkbox)
        self.assertTrue(by_id[new_task.children[0]].checkbox)

    def test_instantiate_unknown_bucket_raises(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        with self.assertRaises(SystemExit):
            cli.instantiate_template("example", "jems", "withdrawal", "NoSuchBucket", commit=True)

    def test_save_dry_run_never_writes(self):
        draft_path = Path(self.tmp.name) / "draft.json"
        _write_json(draft_path, self.template)
        cli.save_template("example", "withdrawal", str(draft_path), commit=False)
        self.assertEqual(cli.list_templates("example"), [])

    def test_save_commit_writes_into_the_store(self):
        draft_path = Path(self.tmp.name) / "draft.json"
        _write_json(draft_path, self.template)
        data = cli.save_template("example", "withdrawal", str(draft_path), commit=True)
        self.assertEqual(data, self.template)
        self.assertEqual(cli.list_templates("example"), ["withdrawal"])
        self.assertEqual(cli.show_template("example", "withdrawal"), self.template)

    def test_delete_dry_run_never_deletes(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        cli.delete_template("example", "withdrawal", commit=False)
        self.assertEqual(cli.list_templates("example"), ["withdrawal"])

    def test_delete_commit_removes_it(self):
        cli.template_store.save_template("example", "withdrawal", self.template)
        cli.delete_template("example", "withdrawal", commit=True)
        self.assertEqual(cli.list_templates("example"), [])

    def test_delete_missing_template_is_a_noop_not_an_error(self):
        cli.delete_template("example", "no-such-template", commit=True)  # must not raise


if __name__ == "__main__":
    unittest.main()
