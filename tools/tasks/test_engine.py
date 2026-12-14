"""Offline tests for engine.py - builds a real DynalistClient (fake token,
never touches the network) and monkeypatches its network-touching instance
methods per test, keeping the real static helpers (index_nodes/
find_child_by_content/walk_descendants) so tests exercise real lookup
logic. Same convention as test_cli.py."""

import contextlib
import io
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import engine

DynalistClient = engine.DynalistClient


def _task_system(pattern=None):
    return {
        "colors": {
            "step_done_not_checked": "green",
            "blocked_on_external_answer": "yellow",
            "vetted_for_unattended_automation": "orange",
            "needs_attention_or_failed": "red",
        },
        "status_rules": {
            "designated_action_step": {"match": "label_pattern", "pattern": pattern},
        },
        "movement": {
            "recurring_templates": {"default_lead_days": 7},
        },
        "housekeeping": {
            "bucket_auto_counts": {"enabled": True, "exclude_buckets": ["Recurring", "Done"]},
            "stale_done_cleanup": {"enabled": True, "stale_after_days": 7},
        },
    }


def _client():
    return DynalistClient(token="fake-token")


def _index(nodes):
    return {n["id"]: n for n in nodes}  # not used directly; DynalistClient.index_nodes does the real work


# -- task_status -----------------------------------------------------------

class TestTaskStatus(unittest.TestCase):
    def _by_id(self, nodes):
        return DynalistClient.index_nodes(nodes)

    def test_childless_unchecked_is_doing(self):
        by_id = self._by_id([{"id": "t", "content": "Task", "children": []}])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "doing")

    def test_checked_task_is_done(self):
        by_id = self._by_id([{"id": "t", "content": "Task", "checked": True, "children": []}])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "done")

    def test_all_children_done_or_green_is_done(self):
        by_id = self._by_id([
            {"id": "t", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Step 1", "checked": True, "children": []},
            {"id": "b", "content": "Step 2", "color": 4, "children": []},  # green
        ])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "done")

    def test_designated_action_step_done_is_waiting(self):
        by_id = self._by_id([
            {"id": "t", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Respond to request", "checked": True, "children": []},
            {"id": "b", "content": "Follow up", "children": []},
        ])
        ts = _task_system(pattern=r"^Respond\b")
        self.assertEqual(engine.task_status(by_id["t"], by_id, ts), "waiting")

    def test_current_step_blocked_color_is_waiting(self):
        by_id = self._by_id([
            {"id": "t", "content": "Task", "children": ["a"]},
            {"id": "a", "content": "Waiting on Taylor", "color": 3, "children": []},  # yellow
        ])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "waiting")

    def test_no_recognized_signal_is_doing(self):
        by_id = self._by_id([
            {"id": "t", "content": "Task", "children": ["a"]},
            {"id": "a", "content": "Some step", "children": []},
        ])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "doing")

    def test_later_yellow_step_not_yet_reached_does_not_block(self):
        """A step colored yellow that isn't the CURRENT (first-incomplete)
        step shouldn't count - matches EXAMPLE's own documented behaviour."""
        by_id = self._by_id([
            {"id": "t", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Step 1", "children": []},  # current, not blocked
            {"id": "b", "content": "Step 2 (later)", "color": 3, "children": []},  # yellow but not current
        ])
        self.assertEqual(engine.task_status(by_id["t"], by_id, _task_system()), "doing")


# -- reconcile / move tasks --------------------------------------------------

class TestReconcile(unittest.TestCase):
    def _setup(self, nodes, pattern=None):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.move_node = MagicMock()
        client.edit_node = MagicMock()
        return client

    def test_task_that_became_waiting_moves_out_of_doing(self):
        # A realistic multistep task: the respond step is done but OTHER
        # steps remain - if it were the only step, the task would just be
        # "done" (see TestTaskStatus), not "waiting".
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "waiting", "content": "Waiting", "children": []},
            {"id": "t1", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Respond to request", "checked": True, "children": []},
            {"id": "b", "content": "Follow up next week", "children": []},
        ]
        client = self._setup(nodes)
        ts = _task_system(pattern=r"^Respond\b")
        moved = engine.reconcile(client, "f1", ts, {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved["waiting"], 1)
        client.move_node.assert_called_once_with("f1", "t1", "waiting", index=0)

    def test_childless_task_never_moved_out_of_waiting(self):
        """Real EXAMPLE-discovered case: a manually-placed single-node task in
        Waiting with zero progress must be left alone."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": []},
            {"id": "waiting", "content": "Waiting", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved, {"doing": 0, "waiting": 0, "done": 0})
        client.move_node.assert_not_called()

    def test_waiting_task_with_no_evidence_stays_in_waiting(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": []},
            {"id": "waiting", "content": "Waiting", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["a"]},
            {"id": "a", "content": "Some unrecognized step", "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved["doing"], 0)
        client.move_node.assert_not_called()

    def test_part_done_waiting_task_stays_in_waiting(self):
        """A task a person moved into Waiting after some of its steps were
        done stays there: earlier progress is not evidence the wait ended."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": []},
            {"id": "waiting", "content": "Waiting", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Custom step", "checked": True, "children": []},
            {"id": "b", "content": "Another step", "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved["doing"], 0)
        client.move_node.assert_not_called()

    def test_waiting_task_with_ready_auto_current_step_moves_to_doing(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": []},
            {"id": "waiting", "content": "Waiting", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["a"]},
            {"id": "a", "content": "Run the migration code", "color": 2,
             "note": "python migrate.py", "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved["doing"], 1)
        client.move_node.assert_called_once_with("f1", "t1", "doing", index=0)

    def test_task_checked_off_directly_moves_to_done(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True)
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_called_once_with("f1", "t1", "done", index=0)

    def test_on_task_done_called_with_content_and_note_after_the_move(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Jane Doe #withdraw", "checked": True,
             "note": "[msg:abc123]", "children": []},
        ]
        client = self._setup(nodes)
        callback = MagicMock()
        engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"},
                          commit=True, on_task_done=callback)
        callback.assert_called_once_with("Jane Doe #withdraw", "[msg:abc123]")

    def test_on_task_done_not_called_on_dry_run(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        callback = MagicMock()
        engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"},
                          commit=False, on_task_done=callback)
        callback.assert_not_called()

    def test_on_task_done_not_called_for_a_non_done_move(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "waiting", "content": "Waiting", "children": []},
            {"id": "t1", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Respond to request", "checked": True, "children": []},
            {"id": "b", "content": "Follow up next week", "children": []},
        ]
        client = self._setup(nodes)
        callback = MagicMock()
        engine.reconcile(client, "f1", _task_system(pattern=r"^Respond\b"),
                          {"doing": "Doing", "waiting": "Waiting"}, commit=True, on_task_done=callback)
        callback.assert_not_called()

    def test_on_task_done_defaults_to_none_and_is_a_no_op(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True)
        self.assertEqual(moved["done"], 1)

    def test_checked_inbox_task_moves_to_done(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["inbox", "done"]},
            {"id": "inbox", "content": "Inbox", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(
            client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True,
        )
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_called_once_with("f1", "t1", "done", index=0)

    def test_done_only_bucket_moves_checked_task_to_done(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["todo", "done"]},
            {"id": "todo", "content": "To Do (2)", "children": ["t1", "t2"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Finished", "checked": True, "children": []},
            {"id": "t2", "content": "Open with steps", "children": ["s1"]},
            {"id": "s1", "content": "Step", "checked": True, "children": []},
        ]
        nodes.append({"id": "s2", "content": "Later step", "children": []})
        nodes[4]["children"].append("s2")
        client = self._setup(nodes)
        moved = engine.reconcile(
            client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True,
            done_only_buckets=["To Do"],
        )
        self.assertEqual(moved, {"doing": 0, "waiting": 0, "done": 1})
        client.move_node.assert_called_once_with("f1", "t1", "done", index=0)

    def test_move_output_names_the_real_source_bucket(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["inbox", "todo", "backlog", "done"]},
            {"id": "inbox", "content": "Inbox", "children": ["t0"]},
            {"id": "todo", "content": "To Do (1)", "children": ["t1"]},
            {"id": "backlog", "content": "Backlog", "children": ["t2"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t0", "content": "From inbox", "checked": True, "children": []},
            {"id": "t1", "content": "From to do", "checked": True, "children": []},
            {"id": "t2", "content": "From backlog", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            engine.reconcile(
                client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=False,
                done_only_buckets=["To Do", "Backlog"],
            )
        text = out.getvalue()
        self.assertIn("'From inbox': inbox -> done", text)
        self.assertIn("'From to do': to do -> done", text)
        self.assertIn("'From backlog': backlog -> done", text)

    def test_bucket_not_listed_in_done_only_buckets_is_left_alone(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["todo", "done"]},
            {"id": "todo", "content": "To Do", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Finished", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True)
        self.assertEqual(moved["done"], 0)
        client.move_node.assert_not_called()

    def test_role_not_mapped_for_this_context_is_skipped_entirely(self):
        """personal-style context: no 'waiting' role at all - only 'doing' is scanned."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True)
        self.assertEqual(moved, {"doing": 0, "waiting": 0, "done": 0})
        client.move_node.assert_not_called()

    def test_dry_run_does_not_call_move_node(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _task_system(), {"doing": "Doing", "done": "Done"}, commit=False)
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_not_called()

    def test_resolved_blocked_step_gets_color_cleared(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["a"]},
            {"id": "a", "content": "Step", "checked": True, "color": 3, "children": []},  # checked but still yellow
        ]
        client = self._setup(nodes)
        engine.reconcile(client, "f1", _task_system(), {"doing": "Doing"}, commit=True)
        client.edit_node.assert_called_once_with("f1", "a", color=0)



def _in_place_task_system(pattern=None):
    ts = _task_system(pattern=pattern)
    ts["movement"] = {"mode": "in_place"}
    ts["status_colors"] = {"doing": "none", "waiting": "yellow", "done": "green"}
    return ts


class TestReconcileInPlaceMode(unittest.TestCase):
    def _setup(self, nodes):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.move_node = MagicMock()
        client.edit_node = MagicMock()
        return client

    def test_waiting_task_gets_flagged_not_moved(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "waiting"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "waiting", "content": "Waiting", "children": []},
            {"id": "t1", "content": "Task", "children": ["a", "b"]},
            {"id": "a", "content": "Respond to request", "checked": True, "children": []},
            {"id": "b", "content": "Follow up next week", "children": []},
        ]
        client = self._setup(nodes)
        ts = _in_place_task_system(pattern=r"^Respond\b")
        moved = engine.reconcile(client, "f1", ts, {"doing": "Doing", "waiting": "Waiting"}, commit=True)
        self.assertEqual(moved["waiting"], 1)
        client.move_node.assert_not_called()
        client.edit_node.assert_any_call("f1", "t1", color=3)  # yellow

    def test_done_task_gets_green_flag_not_moved(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        moved = engine.reconcile(client, "f1", _in_place_task_system(), {"doing": "Doing"}, commit=True)
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_not_called()
        client.edit_node.assert_any_call("f1", "t1", color=4)  # green

    def test_on_task_done_called_in_place_too(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checked": True, "note": "a note", "children": []},
        ]
        client = self._setup(nodes)
        callback = MagicMock()
        engine.reconcile(client, "f1", _in_place_task_system(), {"doing": "Doing"},
                          commit=True, on_task_done=callback)
        callback.assert_called_once_with("Task", "a note")

    def test_dry_run_does_not_edit_color(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        engine.reconcile(client, "f1", _in_place_task_system(), {"doing": "Doing"}, commit=False)
        client.edit_node.assert_not_called()

    def test_default_mode_is_still_move_when_movement_has_no_mode_key(self):
        """movement present but with no "mode" key (e.g. only
        recurring_templates config, as every pre-existing task system has)
        must still behave as "move" - not crash, not accidentally flip to
        in_place."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "done"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "done", "content": "Done", "children": []},
            {"id": "t1", "content": "Task", "checked": True, "children": []},
        ]
        client = self._setup(nodes)
        ts = _task_system()
        ts["movement"] = {"recurring_templates": {"default_lead_days": 7}}
        moved = engine.reconcile(client, "f1", ts, {"doing": "Doing", "done": "Done"}, commit=True)
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_called_once_with("f1", "t1", "done", index=0)
        client.edit_node.assert_not_called()  # no status_colors write in "move" mode


# -- provider-agnostic: client_cls/color_codes parameterization --------------

class TestClientClsParameterization(unittest.TestCase):
    """Proves engine.py genuinely works against a non-Dynalist provider
    (markdown), not just that it accepts the parameter."""

    def test_reconcile_against_markdown_client_cls(self):
        import connector_loader
        import engine
        MarkdownClient, _ = connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)
        LOCAL_MD_COLORS = connector_loader.load_connector_colors("markdown", engine._PROVIDERS_ROOT)

        client = MagicMock(spec=MarkdownClient)
        client.index_nodes = MarkdownClient.index_nodes
        client.read_doc.return_value = {
            "nodes": [
                {"id": "root", "content": "Root", "note": "", "checked": False, "checkbox": False,
                 "color": 0, "heading": 0, "children": ["doing", "done"]},
                {"id": "doing", "content": "Doing", "note": "", "checked": False, "checkbox": False,
                 "color": 0, "heading": 0, "children": ["t1"]},
                {"id": "done", "content": "Done", "note": "", "checked": False, "checkbox": False,
                 "color": 0, "heading": 0, "children": []},
                {"id": "t1", "content": "Task", "note": "", "checked": True, "checkbox": True,
                 "color": 0, "heading": 0, "children": []},
            ]
        }
        moved = engine.reconcile(
            client, "AUTOMATE.md", _task_system(), {"doing": "Doing", "done": "Done"}, commit=True,
            client_cls=MarkdownClient, color_codes=LOCAL_MD_COLORS,
        )
        self.assertEqual(moved["done"], 1)
        client.move_node.assert_called_once_with("AUTOMATE.md", "t1", "done", index=0)


    def test_reconcile_moves_the_right_tasks_on_a_real_markdown_board(self):
        """Markdown ids are positions, so moving one checked task shifts its
        siblings' ids; every checked task, and only those, must reach Done."""
        import connector_loader
        import tempfile
        from pathlib import Path
        MarkdownClient, _ = connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)
        LOCAL_MD_COLORS = connector_loader.load_connector_colors("markdown", engine._PROVIDERS_ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.md"
            path.write_text(
                "# Board\n\n## Inbox (1)\n\n- [x] Done A\n- [ ] Open B\n- [x] Done C\n\n"
                "## Doing\n\n## To Do\n\n- [x] Done D\n- [x] Done E\n- [ ] Open F\n\n"
                "## Done\n\n- [x] Old\n", encoding="utf-8")
            client = MarkdownClient()
            moved = engine.reconcile(
                client, str(path), _task_system(), {"doing": "Doing", "done": "Done"}, commit=True,
                client_cls=MarkdownClient, color_codes=LOCAL_MD_COLORS, done_only_buckets=["To Do"],
            )
            self.assertEqual(moved["done"], 4)
            by_id = client.index_nodes(client.read_doc(str(path))["nodes"])
            self.assertEqual(MarkdownClient.child_contents(by_id, "section::Inbox"), ["Open B"])
            self.assertEqual(MarkdownClient.child_contents(by_id, "section::To Do"), ["Open F"])
            self.assertEqual(
                sorted(MarkdownClient.child_contents(by_id, "section::Done")),
                ["Done A", "Done C", "Done D", "Done E", "Old"],
            )

class TestSweepOnMarkdownBoard(unittest.TestCase):
    """Repros on an invented markdown board: bucket counts must reflect the
    moves the same sweep made, and a task moved into Done lands in the Done
    section (at its top when the context says so), never at the end of the
    file below a later section."""

    BOARD = (
        "# Board\n\n"
        "## Inbox (0)\n\n"
        "## Doing (1)\n\n"
        "- [ ] Paint the lantern stand\n"
        "    - [x] Sand the stand\n"
        "    - [x] Paint the stand\n\n"
        "## To Do (1)\n\n"
        "- [ ] Order the ribbon\n\n"
        "## Done\n\n"
        "- [x] Older finished task\n\n"
        "## Design (0)\n"
    )

    def _sweep(self, task_system, commit=True):
        import connector_loader
        import tempfile
        from pathlib import Path
        MarkdownClient, _ = connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)
        colors = connector_loader.load_connector_colors("markdown", engine._PROVIDERS_ROOT)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "tasks.md"
        path.write_text(self.BOARD, encoding="utf-8")
        client = MarkdownClient()
        statuses = {"doing": "Doing", "waiting": "Waiting", "done": "Done"}
        run = lambda: engine.sweep(
            client, str(path), task_system, statuses, commit=commit,
            client_cls=MarkdownClient, color_codes=colors,
        )
        return client, path, run

    def _kanban(self, **movement):
        system = _task_system()
        system["movement"] = {**system["movement"], **movement}
        system["housekeeping"] = {
            "bucket_auto_counts": {"enabled": True, "exclude_buckets": ["Recurring", "Done"]},
            "stale_done_cleanup": {"enabled": False},
        }
        return system

    def test_counts_reflect_moves_made_in_the_same_sweep(self):
        client, path, run = self._sweep(self._kanban())
        result = run()
        self.assertEqual(result["moved"]["done"], 1)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Doing (0)\n", text)
        self.assertNotIn("## Doing (1)", text)
        # Stable: a second sweep changes nothing.
        result = run()
        self.assertEqual(result["moved"]["done"], 0)
        self.assertEqual(result["bucket_counts_changed"], 0)
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_done_move_goes_to_top_of_done_by_default(self):
        client, path, run = self._sweep(self._kanban())
        run()
        by_id = client.index_nodes(client.read_doc(str(path))["nodes"])
        self.assertEqual(
            client.child_contents(by_id, "section::Done"),
            ["Paint the lantern stand", "Older finished task"],
        )
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.rstrip().endswith("## Design (0)"))

    def test_done_move_goes_to_bottom_of_done_when_configured(self):
        client, path, run = self._sweep(self._kanban(done_items_go_to="end"))
        run()
        by_id = client.index_nodes(client.read_doc(str(path))["nodes"])
        self.assertEqual(
            client.child_contents(by_id, "section::Done"),
            ["Older finished task", "Paint the lantern stand"],
        )
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.rstrip().endswith("## Design (0)"))

    def test_shipped_kanban_task_system_sends_done_to_the_top(self):
        import json
        from pathlib import Path
        kanban = Path(engine.__file__).parent / "task_systems" / "kanban.json"
        system = json.loads(kanban.read_text(encoding="utf-8"))
        self.assertEqual(system["movement"]["done_items_go_to"], "start")

    def test_movement_position_rejects_unknown_value(self):
        with self.assertRaises(ValueError):
            engine._movement_index({"movement": {"done_items_go_to": "middle"}}, "done_items_go_to", "end")


# -- purge_marked_done (sweep) -----------------------------------------------

class TestPurgeMarkedDone(unittest.TestCase):
    """An invented markdown board: only checked Done items with an old
    enough purge marker and no later Keep line are deleted."""

    BOARD = (
        "# Board\n\n"
        "## Inbox (0)\n\n"
        "## Done\n\n"
        "- [x] Hang the lanterns  \n"
        "  AI: Completed - Hung. — Agent/AB  \n"
        "  AI: Purge-ready 2026-11-10 - listed in the Done digest. — Agent/AB\n"
        "    - [x] Buy hooks\n"
        "- [x] Paint the stand  \n"
        "  AI: Purge-ready 2026-11-24 - listed in the Done digest. — Agent/AB\n"
        "- [x] Order the ribbon  \n"
        "  AI: Purge-ready 2026-11-10 - listed in the Done digest. — Agent/AB  \n"
        "  AB: Keep, the ribbon order is still open with the supplier.\n"
        "- [x] Sweep the hall\n"
        "- [ ] Fold the chairs  \n"
        "  AI: Purge-ready 2026-11-10 - listed in the Done digest. — Agent/AB\n"
        "- [x] Stack the tables  \n"
        "  AI: Purge-ready 2026-11-10 - listed in the Done digest. — Agent/AB\n"
        "    - [ ] Count the legs\n"
        "- [x] Return the keys  \n"
        "  AI: Purge-ready 2026-11-12 - listed in the Done digest. — Agent/AB\n\n"
        "## Design (0)\n"
    )
    NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)

    def _board(self):
        import connector_loader
        import tempfile
        from pathlib import Path
        MarkdownClient, _ = connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "tasks.md"
        path.write_text(self.BOARD, encoding="utf-8")
        return MarkdownClient, MarkdownClient(), path

    def _done_titles(self, cls, client, path):
        by_id = client.index_nodes(client.read_doc(str(path))["nodes"])
        return cls.child_contents(by_id, "section::Done")

    def test_dry_run_counts_and_writes_nothing(self):
        cls, client, path = self._board()
        purged = engine.purge_marked_done(
            client, str(path), {"done": "Done"}, commit=False, now=self.NOW, client_cls=cls,
        )
        self.assertEqual(purged, 2)
        self.assertEqual(path.read_text(encoding="utf-8"), self.BOARD)

    def test_commit_deletes_only_eligible_items_with_their_subtasks(self):
        cls, client, path = self._board()
        purged = engine.purge_marked_done(
            client, str(path), {"done": "Done"}, commit=True, now=self.NOW, client_cls=cls,
        )
        self.assertEqual(purged, 2)
        self.assertEqual(
            self._done_titles(cls, client, path),
            ["Paint the stand", "Order the ribbon", "Sweep the hall", "Fold the chairs", "Stack the tables"],
        )
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("Buy hooks", text)
        self.assertIn("Count the legs", text)
        self.assertTrue(text.rstrip().endswith("## Design (0)"))
        # A second run finds nothing more.
        self.assertEqual(engine.purge_marked_done(
            client, str(path), {"done": "Done"}, commit=True, now=self.NOW, client_cls=cls,
        ), 0)

    def test_after_days_and_marker_are_configurable(self):
        cls, client, path = self._board()
        purged = engine.purge_marked_done(
            client, str(path), {"done": "Done"}, after_days=15, commit=False, now=self.NOW, client_cls=cls,
        )
        self.assertEqual(purged, 1)
        self.assertEqual(engine.purge_marked_done(
            client, str(path), {"done": "Done"}, marker="AI: Purge after", commit=False,
            now=self.NOW, client_cls=cls,
        ), 0)

    def test_marker_date_parsing(self):
        self.assertEqual(engine._purge_marker_date("AI: Purge-ready 2026-11-10 - x", "AI: Purge-ready"),
                         date(2026, 11, 10))
        self.assertIsNone(engine._purge_marker_date("AI: Completed - done.", "AI: Purge-ready"))
        self.assertIsNone(engine._purge_marker_date(
            "AI: Purge-ready 2026-11-10 - x\nJK: Keep, still needed", "AI: Purge-ready"))
        # A newer listing after a Keep counts again.
        self.assertEqual(engine._purge_marker_date(
            "AI: Purge-ready 2026-11-03\nJJ: Keep\nAI: Purge-ready 2026-11-17", "AI: Purge-ready"),
            date(2026, 11, 17))

    def test_sweep_runs_it_only_when_enabled(self):
        import connector_loader
        colors = connector_loader.load_connector_colors("markdown", engine._PROVIDERS_ROOT)
        statuses = {"doing": "Doing", "waiting": "Waiting", "done": "Done"}
        for enabled, expected in ((False, 0), (True, 2)):
            cls, client, path = self._board()
            system = _task_system()
            system["housekeeping"] = {
                "bucket_auto_counts": {"enabled": False},
                "stale_done_cleanup": {"enabled": False},
                "purge_marked_done": {"enabled": enabled, "after_days": 7},
            }
            with patch.object(engine, "datetime", wraps=datetime) as fake_dt:
                fake_dt.now.return_value = self.NOW
                result = engine.sweep(client, str(path), system, statuses, commit=True,
                                      client_cls=cls, color_codes=colors)
            self.assertEqual(result["done_purged"], expected)

    def test_shipped_kanban_task_system_keeps_it_off(self):
        import json
        from pathlib import Path
        kanban = Path(engine.__file__).parent / "task_systems" / "kanban.json"
        system = json.loads(kanban.read_text(encoding="utf-8"))
        self.assertFalse(system["housekeeping"]["purge_marked_done"]["enabled"])


# -- update_bucket_counts (sweep) --------------------------------------------

class TestUpdateBucketCounts(unittest.TestCase):
    def test_stamps_incomplete_count(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing", "recurring", "done"]},
            {"id": "doing", "content": "Doing", "children": ["a", "b", "c"]},
            {"id": "a", "content": "Task 1", "checked": False, "children": []},
            {"id": "b", "content": "Task 2", "checked": True, "children": []},
            {"id": "c", "content": "Task 3", "checked": False, "children": []},
            {"id": "recurring", "content": "Recurring", "children": ["x"]},
            {"id": "x", "content": "Template", "children": []},
            {"id": "done", "content": "Done", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        changed = engine.update_bucket_counts(client, "f1", _task_system(), commit=True)
        self.assertEqual(changed, 1)  # only Doing - Recurring/Done excluded
        client.edit_node.assert_called_once_with("f1", "doing", content="Doing (2)")

    def test_no_change_when_count_already_correct(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing (1)", "children": ["a"]},
            {"id": "a", "content": "Task", "checked": False, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        changed = engine.update_bucket_counts(client, "f1", _task_system(), commit=True)
        self.assertEqual(changed, 0)
        client.edit_node.assert_not_called()

    def test_skipped_when_provider_cannot_rename_buckets(self):
        client = MagicMock()
        client.supports_bucket_rename = False
        changed = engine.update_bucket_counts(client, "f1", _task_system(), commit=True)
        self.assertEqual(changed, 0)
        client.read_doc.assert_not_called()
        client.edit_node.assert_not_called()

    def test_stamps_counts_on_markdown_section_headings(self):
        import connector_loader
        import tempfile
        from pathlib import Path
        MarkdownClient, _ = connector_loader.load_connector("markdown", engine._PROVIDERS_ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks.md"
            path.write_text(
                "# Board\n\n## Doing (5)\n\n- [ ] Task 1\n- [x] Task 2\n- [ ] Task 3\n\n"
                "## Done\n\n- [x] Old\n", encoding="utf-8")
            client = MarkdownClient()
            changed = engine.update_bucket_counts(client, str(path), _task_system(), commit=True)
            self.assertEqual(changed, 1)
            text = path.read_text(encoding="utf-8")
            self.assertIn("## Doing (2)\n", text)
            self.assertIn("## Done\n", text)
            self.assertEqual(engine.update_bucket_counts(client, str(path), _task_system(), commit=True), 0)


# -- copy_recurring_dated_tasks -----------------------------------------------

class TestCopyRecurringDatedTasks(unittest.TestCase):
    def _nodes(self, due_note):
        return [
            {"id": "root", "content": "Root", "children": ["recurring", "doing"]},
            {"id": "recurring", "content": "Recurring", "children": ["tmpl"]},
            {"id": "tmpl", "content": "Issue T4As", "note": due_note, "children": []},
            {"id": "doing", "content": "Doing", "children": []},
        ]

    def test_copies_when_due_within_lead_window(self):
        due = (date.today() + timedelta(days=3)).isoformat()
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes(f"!({due})")})
        client.insert_node = MagicMock(return_value="new1")
        client.edit_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(client, "f1", {"doing": "Doing"}, lead_days=7, commit=True)
        self.assertEqual(copied, 1)
        client.insert_node.assert_called_once()

    def test_skips_overdue_unbumped_date(self):
        due = (date.today() - timedelta(days=5)).isoformat()
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes(f"!({due})")})
        client.insert_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(client, "f1", {"doing": "Doing"}, lead_days=7, commit=True)
        self.assertEqual(copied, 0)
        client.insert_node.assert_not_called()

    def test_skips_date_too_far_out(self):
        due = (date.today() + timedelta(days=30)).isoformat()
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes(f"!({due})")})
        client.insert_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(client, "f1", {"doing": "Doing"}, lead_days=7, commit=True)
        self.assertEqual(copied, 0)

    def test_already_copied_for_this_exact_date_is_not_duplicated(self):
        due = (date.today() + timedelta(days=3)).isoformat()
        nodes = self._nodes(f"!({due})")
        nodes.append({"id": "copy1", "content": "Issue T4As", "note": f"[template-date:{due}]", "children": []})
        nodes[3]["children"] = ["copy1"]  # under Doing already
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(client, "f1", {"doing": "Doing"}, lead_days=7, commit=True)
        self.assertEqual(copied, 0)
        client.insert_node.assert_not_called()

    def test_platform_given_translates_the_copys_own_steps(self):
        due = (date.today() + timedelta(days=3)).isoformat()
        nodes = self._nodes(f"!({due})")
        nodes[2]["children"] = ["step1"]
        nodes.append({"id": "step1", "content": "Run it", "color": 2,
                       "note": "#tasks migrate-example", "children": []})
        post_copy_nodes = [
            {"id": "root", "content": "Root", "children": ["recurring", "doing"]},
            {"id": "recurring", "content": "Recurring", "children": ["tmpl"]},
            {"id": "tmpl", "content": "Issue T4As", "note": f"!({due})", "children": ["step1"]},
            {"id": "step1", "content": "Run it", "color": 2, "note": "#tasks migrate-example", "children": []},
            {"id": "doing", "content": "Doing", "children": ["new_task"]},
            {"id": "new_task", "content": "Issue T4As", "children": ["new_step"]},
            {"id": "new_step", "content": "Run it", "color": 2, "note": "#tasks migrate-example", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(side_effect=[{"nodes": nodes}, {"nodes": post_copy_nodes}, {"nodes": post_copy_nodes}])
        client.insert_node = MagicMock(side_effect=["new_task", "new_step"])
        client.edit_node = MagicMock()
        with patch.object(engine.command_template_loader, "render_command_template",
                           return_value="python C:/dev/example/Migration/migrate_to_jems.py") as mock_render:
            copied = engine.copy_recurring_dated_tasks(
                client, "f1", {"doing": "Doing"}, lead_days=7, commit=True, platform="python-powershell",
            )
        self.assertEqual(copied, 1)
        mock_render.assert_called_once_with("tasks", "migrate-example", "python-powershell", {})
        client.edit_node.assert_any_call(
            "f1", "new_step", note="#tasks migrate-example\n\npython C:/dev/example/Migration/migrate_to_jems.py",
        )

    def test_checkbox_settings_apply_to_dated_template_tree(self):
        due = (date.today() + timedelta(days=3)).isoformat()
        nodes = self._nodes(f"!({due})")
        nodes[2]["children"] = ["step1"]
        nodes.append({
            "id": "step1", "content": "Run it", "checkbox": False, "children": [],
        })
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock(side_effect=["new_task", "new_step"])
        client.edit_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(
            client, "f1", {"doing": "Doing"}, lead_days=7, commit=True,
            checkboxes={"parent_tasks": False, "child_steps": True},
        )
        self.assertEqual(copied, 1)
        self.assertFalse(client.insert_node.call_args_list[0].kwargs["checkbox"])
        self.assertTrue(client.insert_node.call_args_list[1].kwargs["checkbox"])

    def test_no_platform_given_skips_translation_entirely(self):
        due = (date.today() + timedelta(days=3)).isoformat()
        nodes = self._nodes(f"!({due})")
        nodes[2]["children"] = ["step1"]
        nodes.append({"id": "step1", "content": "Run it", "color": 2,
                       "note": "#tasks migrate-example", "children": []})
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock(side_effect=["new_task", "new_step"])
        client.edit_node = MagicMock()
        copied = engine.copy_recurring_dated_tasks(client, "f1", {"doing": "Doing"}, lead_days=7, commit=True)
        self.assertEqual(copied, 1)
        # only the [template-date:...] tag edit, no translation edit
        self.assertEqual(client.edit_node.call_count, 1)


# -- find_recurring_template / copy_recurring_template -----------------------

class TestFindRecurringTemplate(unittest.TestCase):
    def _by_id(self, nodes):
        return DynalistClient.index_nodes(nodes)

    def test_finds_a_tag_nested_two_levels_deep(self):
        by_id = self._by_id([
            {"id": "recurring", "content": "Recurring", "children": ["reg"]},
            {"id": "reg", "content": "Process registration", "children": ["withdraw"]},
            {"id": "withdraw", "content": "Process withdrawal #withdraw", "children": []},
        ])
        found = engine.find_recurring_template(by_id, "recurring", "#withdraw")
        self.assertEqual(found.id, "withdraw")

    def test_no_matching_tag_returns_none(self):
        by_id = self._by_id([
            {"id": "recurring", "content": "Recurring", "children": ["other"]},
            {"id": "other", "content": "Something else #switch", "children": []},
        ])
        self.assertIsNone(engine.find_recurring_template(by_id, "recurring", "#withdraw"))

    def test_matches_tag_as_substring_not_whole_word_only(self):
        """Same f"#{key}" in text convention _source_instance_for_text()/
        _task_matches_deletion() already use elsewhere - a tag doesn't
        need to be its own whole word."""
        by_id = self._by_id([
            {"id": "recurring", "content": "Recurring", "children": ["t"]},
            {"id": "t", "content": "Handle #withdrawal-adjacent case", "children": []},
        ])
        self.assertEqual(engine.find_recurring_template(by_id, "recurring", "#withdraw").id, "t")

    def test_direct_template_takes_precedence_over_nested_legacy_template(self):
        by_id = self._by_id([
            {"id": "recurring", "content": "Recurring", "children": ["new", "category"]},
            {"id": "new", "content": "Process withdrawal #withdraw", "children": []},
            {"id": "category", "content": "Process registration", "children": ["legacy"]},
            {"id": "legacy", "content": "Process withdrawal #withdraw", "children": []},
        ])
        self.assertEqual(engine.find_recurring_template(by_id, "recurring", "#withdraw").id, "new")


class TestCopyRecurringTemplate(unittest.TestCase):
    def _by_id(self):
        return DynalistClient.index_nodes([
            {"id": "recurring", "content": "Recurring", "children": ["reg"]},
            {"id": "reg", "content": "Process registration", "children": ["withdraw"]},
            {"id": "withdraw", "content": "Process withdrawal #withdraw", "note": "", "children": ["step1"]},
            {"id": "step1", "content": "Respond to request", "note": "", "color": 0, "children": []},
            {"id": "doing", "content": "Doing", "children": []},
        ])

    def test_copies_the_matched_template_live(self):
        by_id = self._by_id()
        client = _client()
        client.insert_node = MagicMock(side_effect=["new_task", "new_step"])
        new_id = engine.copy_recurring_template(client, "f1", by_id, "recurring", "#withdraw", "doing")
        self.assertEqual(new_id, "new_task")
        client.insert_node.assert_any_call(
            "f1", "doing", "Process withdrawal #withdraw", note="", index=0, checkbox=False, checked=False, color=0,
        )
        client.insert_node.assert_any_call(
            "f1", "new_task", "Respond to request", note="", index=0, checkbox=False, checked=False, color=0,
        )

    def test_no_matching_template_copies_nothing(self):
        by_id = self._by_id()
        client = _client()
        client.insert_node = MagicMock()
        new_id = engine.copy_recurring_template(client, "f1", by_id, "recurring", "#nonexistent", "doing")
        self.assertIsNone(new_id)
        client.insert_node.assert_not_called()

    def test_copies_steps_without_copying_template_root(self):
        by_id = self._by_id()
        client = _client()
        client.insert_node = MagicMock(side_effect=["new_step"])
        copied_ids = engine.copy_recurring_template_steps(
            client, "f1", by_id, "recurring", "#withdraw", "existing_task"
        )
        self.assertEqual(copied_ids, ["new_step"])
        client.insert_node.assert_called_once_with(
            "f1", "existing_task", "Respond to request", note="", index=0,
            checkbox=False, checked=False, color=0,
        )

    def test_step_copy_uses_child_checkbox_setting(self):
        by_id = self._by_id()
        client = _client()
        client.insert_node = MagicMock(side_effect=["new_step"])
        engine.copy_recurring_template_steps(
            client, "f1", by_id, "recurring", "#withdraw", "existing_task",
            checkboxes={"parent_tasks": False, "child_steps": True},
        )
        self.assertTrue(client.insert_node.call_args.kwargs["checkbox"])

    def test_steps_copy_returns_none_when_template_is_missing(self):
        by_id = self._by_id()
        client = _client()
        client.insert_node = MagicMock()
        self.assertIsNone(
            engine.copy_recurring_template_steps(
                client, "f1", by_id, "recurring", "#missing", "existing_task"
            )
        )
        client.insert_node.assert_not_called()

    def test_steps_copy_fails_if_template_references_a_missing_step(self):
        by_id = DynalistClient.index_nodes([
            {"id": "recurring", "content": "Recurring", "children": ["withdraw"]},
            {"id": "withdraw", "content": "Process withdrawal #withdraw", "children": ["missing"]},
        ])
        client = _client()
        client.insert_node = MagicMock()
        with self.assertRaisesRegex(RuntimeError, "references missing step"):
            engine.copy_recurring_template_steps(
                client, "f1", by_id, "recurring", "#withdraw", "existing_task"
            )
        client.insert_node.assert_not_called()

    def test_steps_copy_fails_if_a_nested_step_references_a_missing_child(self):
        by_id = DynalistClient.index_nodes([
            {"id": "recurring", "content": "Recurring", "children": ["withdraw"]},
            {"id": "withdraw", "content": "Process withdrawal #withdraw", "children": ["step"]},
            {"id": "step", "content": "Step", "children": ["missing"]},
        ])
        client = _client()
        client.insert_node = MagicMock()
        with self.assertRaisesRegex(RuntimeError, "references missing child"):
            engine.copy_recurring_template_steps(
                client, "f1", by_id, "recurring", "#withdraw", "existing_task"
            )
        client.insert_node.assert_not_called()


# -- resolve_template_conditions ---------------------------------------------

def _live_dynalist(nodes):
    """A fake client whose read_doc/move_node/delete_node/edit_node all
    operate on ONE shared, mutable node list - resolve_template_
    conditions() re-reads the doc after every mutation, so the fake needs
    to actually reflect prior writes, not just record calls."""
    state = [dict(n, note=n.get("note", ""), color=n.get("color", 0),
                  children=list(n.get("children", []))) for n in nodes]

    def _by_id():
        return {n["id"]: n for n in state}

    def read_doc(file_id):
        return {"nodes": [dict(n) for n in state]}

    def move_node(file_id, node_id, new_parent_id, index=-1):
        for n in state:
            if node_id in n["children"]:
                n["children"].remove(node_id)
        target = _by_id()[new_parent_id]
        if index < 0 or index > len(target["children"]):
            target["children"].append(node_id)
        else:
            target["children"].insert(index, node_id)

    def delete_node(file_id, node_id):
        by_id = _by_id()
        to_delete, stack = [], [node_id]
        while stack:
            nid = stack.pop()
            to_delete.append(nid)
            stack.extend(by_id.get(nid, {}).get("children", []))
        for n in state:
            if node_id in n["children"]:
                n["children"].remove(node_id)
        state[:] = [n for n in state if n["id"] not in to_delete]

    def edit_node(file_id, node_id, content=None, note=None, checked=None, color=None):
        n = _by_id()[node_id]
        if content is not None:
            n["content"] = content
        if note is not None:
            n["note"] = note
        if checked is not None:
            n["checked"] = checked
        if color is not None:
            n["color"] = color

    client = _client()
    client.read_doc = MagicMock(side_effect=read_doc)
    client.move_node = MagicMock(side_effect=move_node)
    client.delete_node = MagicMock(side_effect=delete_node)
    client.edit_node = MagicMock(side_effect=edit_node)
    return client, state


class TestResolveTemplateConditions(unittest.TestCase):
    def _final_by_id(self, state):
        return DynalistClient.index_nodes(state)

    def test_inline_qualifier_match_keeps_step_and_strips_bracket(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["step1"]},
            {"id": "step1", "content": "Add approval PDF to payment [PayPal or Credit Card only]", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "PayPal"})
        by_id = self._final_by_id(state)
        self.assertIn("step1", by_id)
        self.assertEqual(by_id["step1"].content, "Add approval PDF to payment")

    def test_inline_qualifier_no_match_deletes_step(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["step1"]},
            {"id": "step1", "content": "Add cheque # to refund [Cheque or E-Transfer only]", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "PayPal"})
        by_id = self._final_by_id(state)
        self.assertNotIn("step1", by_id)
        self.assertNotIn("step1", by_id["task"].children)

    def test_unqualified_step_is_untouched(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["step1"]},
            {"id": "step1", "content": "Reconcile payments", "note": "python reconcile_payments.py --commit", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "PayPal"})
        client.edit_node.assert_not_called()
        client.delete_node.assert_not_called()
        by_id = self._final_by_id(state)
        self.assertEqual(by_id["step1"].note, "python reconcile_payments.py --commit")

    def test_branch_promotes_matching_case_and_drops_siblings(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["respond", "next_step"]},
            {"id": "respond", "content": "Respond to request", "children": ["branch"]},
            {"id": "branch", "content": "[Payment Method]", "children": ["paypal_case", "cheque_case"]},
            {"id": "paypal_case", "content": "PayPal, Credit Card",
             "note": "Pending registrar approval...", "children": []},
            {"id": "cheque_case", "content": "Cheque, E-Transfer",
             "note": "We will issue a refund cheque...", "children": []},
            {"id": "next_step", "content": "Process withdrawal", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "PayPal"})
        by_id = self._final_by_id(state)
        self.assertNotIn("branch", by_id)
        self.assertNotIn("cheque_case", by_id)
        self.assertIn("paypal_case", by_id)
        # promoted to "respond"'s own child list, replacing "branch" 1:1
        self.assertEqual(by_id["respond"].children, ["paypal_case"])
        self.assertEqual(by_id["task"].children, ["respond", "next_step"])

    def test_branch_falls_back_to_other_when_no_case_matches(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["branch"]},
            {"id": "branch", "content": "[Payment Method]", "children": ["paypal_case", "fallback"]},
            {"id": "paypal_case", "content": "PayPal, Credit Card", "children": []},
            {"id": "fallback", "content": "Other", "note": "Contact Sam for this method", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "Interac e-Transfer"})
        by_id = self._final_by_id(state)
        self.assertNotIn("branch", by_id)
        self.assertNotIn("paypal_case", by_id)
        self.assertIn("fallback", by_id)
        self.assertEqual(by_id["task"].children, ["fallback"])

    def test_branch_no_match_and_no_fallback_raises(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["branch"]},
            {"id": "branch", "content": "[Payment Method]", "children": ["paypal_case"]},
            {"id": "paypal_case", "content": "PayPal, Credit Card", "children": []},
        ])
        with self.assertRaises(engine.UnresolvedBranchError) as ctx:
            engine.resolve_template_conditions(client, "f1", "task", {"payment method": "Cheque"})
        self.assertEqual(ctx.exception.field, "payment method")
        self.assertEqual(ctx.exception.value, "Cheque")

    def test_promoted_branch_case_is_itself_resolved_recursively(self):
        """A branch case can carry its own further conditions - resolving
        stops the traversal from just abandoning them once promoted."""
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["branch"]},
            {"id": "branch", "content": "[Payment Method]", "children": ["paypal_case"]},
            {"id": "paypal_case", "content": "PayPal, Credit Card", "children": ["nested"]},
            {"id": "nested", "content": "Add approval PDF to payment [PayPal or Credit Card only]", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"payment method": "PayPal"})
        by_id = self._final_by_id(state)
        self.assertIn("nested", by_id)
        self.assertEqual(by_id["nested"].content, "Add approval PDF to payment")

    def test_field_matching_is_case_insensitive(self):
        client, state = _live_dynalist([
            {"id": "task", "content": "Jane Doe #withdraw", "children": ["branch"]},
            {"id": "branch", "content": "[payment method]", "children": ["paypal_case", "fallback"]},
            {"id": "paypal_case", "content": "paypal", "children": []},
            {"id": "fallback", "content": "other", "children": []},
        ])
        engine.resolve_template_conditions(client, "f1", "task", {"Payment Method": "PayPal"})
        by_id = self._final_by_id(state)
        self.assertIn("paypal_case", by_id)
        self.assertNotIn("fallback", by_id)


# -- _looks_like_archive_bucket / _archive_path ------------------------------

class TestLooksLikeArchiveBucket(unittest.TestCase):
    def test_bare_year_is_archive_bucket_under_any_scheme(self):
        self.assertTrue(engine._looks_like_archive_bucket("2024", "year_month"))
        self.assertTrue(engine._looks_like_archive_bucket("2024", "year_season"))
        self.assertTrue(engine._looks_like_archive_bucket("2024", "flat"))

    def test_month_abbr_only_matches_under_year_month(self):
        self.assertTrue(engine._looks_like_archive_bucket("Sep", "year_month"))
        self.assertFalse(engine._looks_like_archive_bucket("Sep", "year_season"))
        self.assertFalse(engine._looks_like_archive_bucket("Sep", "flat"))

    def test_season_only_matches_under_year_season(self):
        self.assertTrue(engine._looks_like_archive_bucket("Fall", "year_season"))
        self.assertFalse(engine._looks_like_archive_bucket("Fall", "year_month"))

    def test_real_item_content_never_matches(self):
        self.assertFalse(engine._looks_like_archive_bucket("Set up My Business Account #jems", "year_month"))
        self.assertFalse(engine._looks_like_archive_bucket("Xmas 2024", "year_month"))  # not a BARE year


class TestArchivePath(unittest.TestCase):
    def test_year_month(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(engine._archive_path(ms, "year_month"), ["2026", "Sep"])

    def test_year_season(self):
        ms = int(datetime(2026, 1, 15, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(engine._archive_path(ms, "year_season"), ["2026", "Winter"])

    def test_flat_has_no_path(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(engine._archive_path(ms, "flat"), [])


# -- file_unsorted_done_tasks --------------------------------------------------

class TestFileUnsortedDoneTasks(unittest.TestCase):
    def test_files_loose_item_into_new_year_month_bucket(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["loose"]},
            {"id": "loose", "content": "Set up My Business Account #jems", "modified": ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock(side_effect=["year-id", "month-id"])
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=True
        )
        self.assertEqual(filed, 1)
        client.insert_node.assert_any_call("f1", "done", "2026", checkbox=False)
        client.insert_node.assert_any_call("f1", "year-id", "Sep", checkbox=False)
        client.move_node.assert_called_once_with("f1", "loose", "month-id")

    def test_embedded_date_in_title_wins_over_modified_timestamp(self):
        """Real live case: a daily-note-style cluster like '! ' whose modified timestamp drifted years later (last touched during some cleanup pass) must still file under its OWN title's date, not wherever `modified` happens to point - the operator's own explicit call when this divergence was found."""
        modified_much_later = int(datetime(2025, 3, 1, tzinfo=timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["daily"]},
            {"id": "daily", "content": "!(2023-06-15) ", "modified": modified_much_later, "children": ["a"]},
            {"id": "a", "content": "Puzzle", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock(side_effect=["year-id", "month-id"])
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=True
        )
        self.assertEqual(filed, 1)
        client.insert_node.assert_any_call("f1", "done", "2023", checkbox=False)
        client.insert_node.assert_any_call("f1", "year-id", "Jun", checkbox=False)

    def test_existing_year_bucket_is_reused_not_duplicated(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["2026", "loose"]},
            {"id": "2026", "content": "2026", "children": []},
            {"id": "loose", "content": "Some completed thing", "modified": ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock(return_value="sep-id")  # only Sep needs creating
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=True
        )
        self.assertEqual(filed, 1)
        client.insert_node.assert_called_once_with("f1", "2026", "Sep", checkbox=False)
        client.move_node.assert_called_once_with("f1", "loose", "sep-id")

    def test_bare_year_and_month_buckets_are_never_filed_as_items(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["2026"]},
            {"id": "2026", "content": "2026", "children": ["sep"]},
            {"id": "sep", "content": "Sep", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=True
        )
        self.assertEqual(filed, 0)
        client.move_node.assert_not_called()

    def test_item_with_no_modified_timestamp_is_left_in_place(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["loose"]},
            {"id": "loose", "content": "Ancient item, no timestamp", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=True
        )
        self.assertEqual(filed, 0)
        client.move_node.assert_not_called()

    def test_flat_scheme_files_nothing(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["loose"]},
            {"id": "loose", "content": "Item", "modified": ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(client, "f1", {"done": "Done"}, {"scheme": "flat"}, commit=True)
        self.assertEqual(filed, 0)
        filed_none = engine.file_unsorted_done_tasks(client, "f1", {"done": "Done"}, None, commit=True)
        self.assertEqual(filed_none, 0)

    def test_dry_run_does_not_write(self):
        ms = int(datetime(2026, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["loose"]},
            {"id": "loose", "content": "Item", "modified": ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.insert_node = MagicMock()
        client.move_node = MagicMock()
        filed = engine.file_unsorted_done_tasks(
            client, "f1", {"done": "Done"}, {"scheme": "year_month", "enabled": True}, commit=False
        )
        self.assertEqual(filed, 1)
        client.insert_node.assert_not_called()
        client.move_node.assert_not_called()


# -- clear_stale_done_subtasks -----------------------------------------------

class TestClearStaleDoneSubtasks(unittest.TestCase):
    def test_clears_children_of_task_stale_past_threshold(self):
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checkbox": True, "checked": True, "modified": old_ms, "children": ["a"]},
            {"id": "a", "content": "Old step note", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(client, "f1", {"done": "Done"}, stale_days=7, commit=True)
        self.assertEqual(cleared, 1)
        client.delete_node.assert_called_once_with("f1", "a")

    def test_recent_task_not_cleared(self):
        recent_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checkbox": True, "checked": True, "modified": recent_ms, "children": ["a"]},
            {"id": "a", "content": "Step", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(client, "f1", {"done": "Done"}, stale_days=7, commit=True)
        self.assertEqual(cleared, 0)
        client.delete_node.assert_not_called()

    def test_task_with_no_children_is_skipped(self):
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["t1"]},
            {"id": "t1", "content": "Task", "checkbox": True, "checked": True, "modified": old_ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(client, "f1", {"done": "Done"}, stale_days=7, commit=True)
        self.assertEqual(cleared, 0)

    def test_organizational_non_checkbox_levels_are_walked_through(self):
        """Year/Session-style non-checkbox nesting (EXAMPLE's own convention)
        shouldn't be treated as tasks themselves."""
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["year"]},
            {"id": "year", "content": "2026", "checkbox": False, "children": ["t1"]},
            {"id": "t1", "content": "Task", "checkbox": True, "checked": True, "modified": old_ms, "children": ["a"]},
            {"id": "a", "content": "Step", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(client, "f1", {"done": "Done"}, stale_days=7, commit=True)
        self.assertEqual(cleared, 1)

    def test_done_bucket_itself_is_never_treated_as_a_task(self):
        """Regression test: the Done node's own content ('Done') doesn't
        look like an archive bucket either - it must never be collected as
        a candidate task itself (an earlier version of this code did
        exactly that, which would have deleted every direct child of Done
        as "stale subtasks" the first time this ran against a real,
        checkbox-free document)."""
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "modified": old_ms, "children": ["a", "b"]},
            {"id": "a", "content": "Some completed thing", "modified": old_ms, "children": []},
            {"id": "b", "content": "Another completed thing", "modified": old_ms, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(client, "f1", {"done": "Done"}, stale_days=7, commit=True)
        self.assertEqual(cleared, 0)  # neither child has children of its own to clear
        client.delete_node.assert_not_called()

    def test_real_shape_no_checkbox_topical_item_under_year_is_cleared(self):
        """Matches the operator's actual live documents: nothing sets checkbox=True
        anywhere, including real completed items with their own sub-steps -
        classification must come entirely from content shape (a bare year)
        via the done_archive scheme, not the checkbox field."""
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=10)).timestamp() * 1000)
        nodes = [
            {"id": "root", "content": "Root", "children": ["done"]},
            {"id": "done", "content": "Done", "children": ["2024"]},
            {"id": "2024", "content": "2024", "children": ["proj"]},
            {"id": "proj", "content": "Set up My Business Account #jems", "modified": old_ms, "children": ["s1", "s2"]},
            {"id": "s1", "content": "Get HST #", "children": []},
            {"id": "s2", "content": "Buy tracking software?", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.delete_node = MagicMock()
        cleared = engine.clear_stale_done_subtasks(
            client, "f1", {"done": "Done"}, done_archive={"scheme": "year_month"}, stale_days=7, commit=True
        )
        self.assertEqual(cleared, 1)
        self.assertEqual(client.delete_node.call_count, 2)


# -- find_auto_candidates ------------------------------------------------

class TestFindAutoCandidates(unittest.TestCase):
    def test_finds_auto_action_tagged_step_in_doing(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Withdraw member", "children": ["s1", "s2"]},
            {"id": "s1", "content": "Confirm with member", "checked": True, "children": []},
            {"id": "s2", "content": "Add the refund entry", "color": 2,
             "note": "[action:bookkeeping.create_refund_entry]", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(
            client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}
        )
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(c["task_id"], "t1")
        self.assertEqual(c["step_id"], "s2")
        self.assertEqual(c["kind"], "action")
        self.assertEqual(c["action_tool"], "bookkeeping")
        self.assertEqual(c["action_name"], "create_refund_entry")

    def test_never_calls_edit_or_insert(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "[action:bookkeeping.x]", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        client.insert_node = MagicMock()
        engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        client.edit_node.assert_not_called()
        client.insert_node.assert_not_called()

    def test_auto_step_without_action_tag_is_a_command_candidate(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2,
             "note": "python C:/dev/example/Migration/migrate_to_jems.py", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["kind"], "command")
        self.assertEqual(candidates[0]["command"], "python C:/dev/example/Migration/migrate_to_jems.py")

    def test_auto_step_with_empty_note_is_excluded(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(candidates, [])

    def test_non_current_auto_step_is_not_a_candidate(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1", "s2"]},
            {"id": "s1", "content": "Not done yet", "children": []},
            {"id": "s2", "content": "Later step", "color": 2,
             "note": "python do_the_thing.py", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(candidates, [])

    def test_action_tagged_step_not_colored_auto_is_not_a_candidate(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 0, "note": "[action:bookkeeping.x]", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(candidates, [])

    def test_scans_waiting_bucket_too(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["waiting"]},
            {"id": "waiting", "content": "Waiting", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "[action:bookkeeping.y]", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(
            client, "f1", _task_system(), {"doing": "Doing", "waiting": "Waiting"}
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["action_tool"], "bookkeeping")
        self.assertEqual(candidates[0]["action_name"], "y")

    def test_untranslated_vocab_step_is_excluded(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "#tasks migrate-example", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(candidates, [])

    def test_translated_vocab_step_returns_only_the_rendered_line(self):
        """The 'command' must be ONLY the rendered second paragraph, not
        the whole two-paragraph note (a real bug found and fixed while
        wiring translate-auto through - run-auto would otherwise have
        tried to shell-execute the vocabulary line too)."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2,
             "note": "#tasks migrate-example\n\npython C:/dev/example/Migration/migrate_to_jems.py", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_auto_candidates(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["kind"], "command")
        self.assertEqual(candidates[0]["command"], "python C:/dev/example/Migration/migrate_to_jems.py")


# -- find_untranslated_auto_vocab_steps --------------------------------------

class TestFindUntranslatedAutoVocabSteps(unittest.TestCase):
    def test_finds_untranslated_vocab_step(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "#tasks migrate-example", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        step_ids = engine.find_untranslated_auto_vocab_steps(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(step_ids, ["s1"])

    def test_already_translated_step_is_excluded(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2,
             "note": "#tasks migrate-example\n\npython already-here.py", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        step_ids = engine.find_untranslated_auto_vocab_steps(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(step_ids, [])

    def test_action_tagged_step_is_excluded(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2, "note": "[action:bookkeeping.x]", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        step_ids = engine.find_untranslated_auto_vocab_steps(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(step_ids, [])

    def test_literal_command_step_is_excluded(self):
        """A hand-written command doesn't match the vocabulary grammar at
        all - not this function's concern."""
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Step", "color": 2,
             "note": "python C:/dev/example/Migration/migrate_to_jems.py", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        step_ids = engine.find_untranslated_auto_vocab_steps(client, "f1", _task_system(), {"doing": "Doing"})
        self.assertEqual(step_ids, [])


# -- parse_auto_command_line -------------------------------------------------

class TestParseAutoCommandLine(unittest.TestCase):
    def test_parses_tool_action_no_flags(self):
        result = engine.parse_auto_command_line("#tasks migrate-example")
        self.assertEqual(result, ("tasks", "migrate-example", {}))

    def test_parses_tool_action_with_flags(self):
        result = engine.parse_auto_command_line(
            "#bookkeeping create-refund-entry -amount 45.00 -member-id 1234"
        )
        self.assertEqual(result, ("bookkeeping", "create-refund-entry",
                                   {"amount": "45.00", "member_id": "1234"}))

    def test_quoted_flag_value_with_spaces(self):
        result = engine.parse_auto_command_line('#messages send -note "please confirm first"')
        self.assertEqual(result, ("messages", "send", {"note": "please confirm first"}))

    def test_hand_written_literal_command_does_not_parse(self):
        """Real live example - must keep falling through to the unchanged
        "command" kind, not be misread as vocabulary."""
        result = engine.parse_auto_command_line("python C:/dev/example/Migration/migrate_to_jems.py")
        self.assertIsNone(result)

    def test_discussion_prose_does_not_parse(self):
        """Real live false positive that prompted this whole grammar."""
        result = engine.parse_auto_command_line(
            "All tools in jems have access to the shared connectors (e.g., outlook account)."
        )
        self.assertIsNone(result)

    def test_empty_line_does_not_parse(self):
        self.assertIsNone(engine.parse_auto_command_line(""))
        self.assertIsNone(engine.parse_auto_command_line(None))

    def test_tool_only_no_action_does_not_parse(self):
        self.assertIsNone(engine.parse_auto_command_line("#tasks"))

    def test_odd_number_of_flag_tokens_does_not_parse(self):
        self.assertIsNone(engine.parse_auto_command_line("#tasks migrate-example -amount"))

    def test_flag_token_not_starting_with_dash_does_not_parse(self):
        self.assertIsNone(engine.parse_auto_command_line("#tasks migrate-example amount 45"))


# -- translate_auto_command_notes --------------------------------------------

class TestTranslateAutoCommandNotes(unittest.TestCase):
    def _nodes(self, note):
        return [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task", "children": ["s1"]},
            {"id": "s1", "content": "Run the migration", "color": 2, "note": note, "children": []},
        ]

    def test_translates_and_writes_new_note_line_on_commit(self):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes("#tasks migrate-example")})
        client.edit_node = MagicMock()
        with patch.object(
            engine.command_template_loader, "render_command_template",
            return_value="python C:/dev/example/Migration/migrate_to_jems.py",
        ) as mock_render:
            counts = engine.translate_auto_command_notes(client, "f1", ["s1"], "python-powershell", commit=True)
        mock_render.assert_called_once_with("tasks", "migrate-example", "python-powershell", {})
        client.edit_node.assert_called_once_with(
            "f1", "s1", note="#tasks migrate-example\n\npython C:/dev/example/Migration/migrate_to_jems.py",
        )
        self.assertEqual(counts, {"translated": 1, "no_template": 0, "already_translated": 0})

    def test_dry_run_never_writes(self):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes("#tasks migrate-example")})
        client.edit_node = MagicMock()
        with patch.object(engine.command_template_loader, "render_command_template", return_value="python x.py"):
            counts = engine.translate_auto_command_notes(client, "f1", ["s1"], "python-powershell", commit=False)
        client.edit_node.assert_not_called()
        self.assertEqual(counts["translated"], 1)

    def test_no_template_published_is_counted_not_an_error(self):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes("#tasks migrate-example")})
        client.edit_node = MagicMock()
        with patch.object(engine.command_template_loader, "render_command_template", return_value=None):
            counts = engine.translate_auto_command_notes(client, "f1", ["s1"], "python-powershell", commit=True)
        client.edit_node.assert_not_called()
        self.assertEqual(counts, {"translated": 0, "no_template": 1, "already_translated": 0})

    def test_already_translated_note_is_skipped(self):
        client = _client()
        client.read_doc = MagicMock(
            return_value={"nodes": self._nodes("#tasks migrate-example\n\npython already-here.py")}
        )
        client.edit_node = MagicMock()
        counts = engine.translate_auto_command_notes(client, "f1", ["s1"], "python-powershell", commit=True)
        client.edit_node.assert_not_called()
        self.assertEqual(counts, {"translated": 0, "no_template": 0, "already_translated": 1})

    def test_non_vocabulary_note_is_untouched(self):
        """Real hand-written literal command - falls straight through,
        never even reaches command_template_loader."""
        client = _client()
        client.read_doc = MagicMock(
            return_value={"nodes": self._nodes("python C:/dev/example/Migration/migrate_to_jems.py")}
        )
        client.edit_node = MagicMock()
        counts = engine.translate_auto_command_notes(client, "f1", ["s1"], "python-powershell", commit=True)
        client.edit_node.assert_not_called()
        self.assertEqual(counts, {"translated": 0, "no_template": 0, "already_translated": 0})


# -- find_session_candidates -------------------------------------------------

class TestFindSessionCandidates(unittest.TestCase):
    def test_tag_on_task_title(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Surface conventions per session #jems #agent", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"])
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(c["bucket"], "Doing")
        self.assertEqual(c["task_id"], "t1")
        self.assertEqual(c["matched_on"], "task")

    def test_tag_on_step_title(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Define jems vocabulary #hub", "children": ["s1"]},
            {"id": "s1", "content": "Check orange tasks #agent", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"])
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(c["matched_on"], "step")
        self.assertEqual(c["step_id"], "s1")
        self.assertEqual(c["task_id"], "t1")

    def test_scans_inbox_not_just_doing_waiting(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["inbox"]},
            {"id": "inbox", "content": "Inbox", "children": ["t1"]},
            {"id": "t1", "content": "New idea #agent", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Inbox", "Doing", "Waiting"])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["bucket"], "Inbox")

    def test_checked_task_is_excluded(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Resolved task #agent", "checked": True, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"])
        self.assertEqual(candidates, [])

    def test_checked_step_is_excluded_even_if_parent_task_is_not(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Parent task, not itself tagged", "children": ["s1", "s2"]},
            {"id": "s1", "content": "Resolved step #agent", "checked": True, "children": []},
            {"id": "s2", "content": "Still open step #agent", "checked": False, "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["step_id"], "s2")

    def test_no_tag_returns_empty(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Plain task #hub", "children": ["s1"]},
            {"id": "s1", "content": "Plain step", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"])
        self.assertEqual(candidates, [])

    def test_never_calls_edit_or_insert(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task #agent", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        client.insert_node = MagicMock()
        engine.find_session_candidates(client, "f1", ["Doing"])
        client.edit_node.assert_not_called()
        client.insert_node.assert_not_called()

    def test_custom_session_tag_replaces_default(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1", "t2"]},
            {"id": "t1", "content": "Review board wording #agent", "children": []},
            {"id": "t2", "content": "Check the board #bot", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        candidates = engine.find_session_candidates(client, "f1", ["Doing"], session_tag="#bot")
        self.assertEqual([c["task_id"] for c in candidates], ["t2"])

    def test_default_tag_is_agent_and_ai_is_the_tool(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1", "t2", "t3"]},
            {"id": "t1", "content": "Add the completion capability #ai", "children": []},
            {"id": "t2", "content": "Draft charter #aide", "children": []},
            {"id": "t3", "content": "Name the tag #agent-review", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        self.assertEqual(engine.find_session_candidates(client, "f1", ["Doing"]), [])

    def test_session_tag_pattern_rejects_non_tag(self):
        for bad in ("ai", "#", "# ai", "#agent.*", ""):
            with self.assertRaises(ValueError):
                engine.session_tag_pattern(bad)


# -- seed_next_task_id / assign_task_ids ------------------------------------

class TestSeedNextTaskId(unittest.TestCase):
    def test_no_existing_ids_starts_at_one(self):
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "Task with no id", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        self.assertEqual(engine.seed_next_task_id(client, "f1"), 1)

    def test_scans_every_node_not_just_top_level(self):
        # a manually-numbered SUBTASK still counts toward the seed, even
        # though assign_task_ids() itself never assigns to subtasks
        nodes = [
            {"id": "root", "content": "Root", "children": ["doing"]},
            {"id": "doing", "content": "Doing", "children": ["t1"]},
            {"id": "t1", "content": "#5 Task", "children": ["s1"]},
            {"id": "s1", "content": "#9 A hand-numbered subtask", "children": []},
        ]
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        self.assertEqual(engine.seed_next_task_id(client, "f1"), 10)


class TestAssignTaskIds(unittest.TestCase):
    def _nodes(self):
        return [
            {"id": "root", "content": "Root", "children": ["doing", "backlog"]},
            {"id": "doing", "content": "Doing", "children": ["t1", "t2"]},
            {"id": "t1", "content": "#3 Already numbered", "children": ["s1"]},
            {"id": "s1", "content": "A subtask, never numbered", "children": []},
            {"id": "t2", "content": "Unnumbered task", "children": []},
            {"id": "backlog", "content": "Backlog", "children": ["t3"]},
            {"id": "t3", "content": "Another unnumbered task", "children": []},
        ]

    def test_assigns_only_unnumbered_top_level_tasks_using_persisted_next_id(self):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes()})
        client.edit_node = MagicMock()
        assigned, next_id = engine.assign_task_ids(client, "f1", ["Doing", "Backlog"], 10, commit=True)
        self.assertEqual(assigned, 2)
        self.assertEqual(next_id, 12)
        client.edit_node.assert_any_call("f1", "t2", content="#10 Unnumbered task")
        client.edit_node.assert_any_call("f1", "t3", content="#11 Another unnumbered task")
        self.assertEqual(client.edit_node.call_count, 2)  # t1 (already numbered), s1 (subtask) untouched

    def test_dry_run_reports_but_does_not_write(self):
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": self._nodes()})
        client.edit_node = MagicMock()
        assigned, next_id = engine.assign_task_ids(client, "f1", ["Doing", "Backlog"], 10, commit=False)
        self.assertEqual(assigned, 2)
        self.assertEqual(next_id, 12)
        client.edit_node.assert_not_called()

    def test_next_id_none_seeds_from_a_scan_first(self):
        nodes = self._nodes()
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        assigned, next_id = engine.assign_task_ids(client, "f1", ["Doing", "Backlog"], None, commit=True)
        self.assertEqual(assigned, 2)
        client.edit_node.assert_any_call("f1", "t2", content="#4 Unnumbered task")
        client.edit_node.assert_any_call("f1", "t3", content="#5 Another unnumbered task")
        self.assertEqual(next_id, 6)

    def test_done_bucket_is_never_numbered(self):
        """Regression: a real live bug - Done holds year/month archive folders, never open tasks, but assign_task_ids used to number them anyway since Done was just another bucket in the list with no special-casing."""
        nodes = self._nodes()
        nodes.append({"id": "done", "content": "Done", "children": ["d1"]})
        nodes.append({"id": "d1", "content": "2017", "children": []})
        nodes[0]["children"].append("done")
        client = _client()
        client.read_doc = MagicMock(return_value={"nodes": nodes})
        client.edit_node = MagicMock()
        assigned, next_id = engine.assign_task_ids(
            client, "f1", ["Doing", "Backlog", "Done"], 10, commit=True, done_bucket="Done",
        )
        self.assertEqual(assigned, 2)  # t2, t3 only - "2017" in Done untouched
        calls = [c.kwargs.get("content") or c.args[-1] for c in client.edit_node.call_args_list]
        self.assertNotIn("#12 2017", calls)
        self.assertEqual(client.edit_node.call_count, 2)


if __name__ == "__main__":
    unittest.main()
