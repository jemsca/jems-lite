import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import message_actions


class TestTaskMessageActions(unittest.TestCase):
    def test_tag_and_colour_triggers_are_provider_neutral(self):
        actions = {
            "delete": {"tags": ["#d", "#x"], "colors": ["blue"]},
            "spam": {"tags": ["#j"]},
            "unsubscribe": {"tags": ["#u"]},
        }
        cases = [
            ("Task #d", None, "Inbox", "delete"),
            ("Task #x", None, "Inbox", "delete"),
            ("Task", "blue", "Inbox", "delete"),
            ("Task #j", None, "Inbox", "spam"),
            ("Task #u", None, "Inbox", "unsubscribe"),
        ]
        for title, color, bucket, expected in cases:
            with self.subTest(title=title, color=color):
                task = SimpleNamespace(content=title, note="", color=color)
                self.assertEqual(
                    message_actions._action_for_task(task, color, [bucket], actions)[0],
                    expected,
                )

    def test_bucket_path_trigger_ignores_provider_count_suffix(self):
        task = SimpleNamespace(content="Remove old task", note="", color=None)
        action, _ = message_actions._action_for_task(
            task, None, ["To Sort", "To Delete (3)"],
            {"delete": {"bucket_paths": [["To Sort", "To Delete"]]}},
        )
        self.assertEqual(action, "delete")

    def test_completed_action_marker_prevents_reprocessing(self):
        task = SimpleNamespace(content="Newsletter #u", note="[task-action:unsubscribe]", color=None)
        self.assertIsNone(message_actions._action_for_task(
            task, None, ["Inbox"], {"unsubscribe": {"tags": ["#u"]}},
        ))

    def test_candidate_scan_excludes_done_and_recurring_buckets(self):
        task = SimpleNamespace(id="task", content="Inbox task", checkbox=True, children=[])
        done_task = SimpleNamespace(id="done-task", content="Done task", checkbox=True, children=[])
        template = SimpleNamespace(id="template", content="Template", checkbox=True, children=[])
        group = SimpleNamespace(id="group", content="Group", checkbox=False, children=["task"])
        inbox = SimpleNamespace(id="inbox", content="Inbox", children=["group"])
        done = SimpleNamespace(id="done", content="Done", children=["done-task"])
        recurring = SimpleNamespace(id="recurring", content="Recurring", children=["template"])
        root = SimpleNamespace(id="root", content="Root", children=["inbox", "done", "recurring"])
        by_id = {
            node.id: node for node in
            (task, done_task, template, group, inbox, done, recurring, root)
        }

        class Provider:
            @staticmethod
            def find_child_by_content(nodes, parent_id, content):
                parent = nodes[parent_id]
                return next(
                    (nodes[child_id] for child_id in parent.children
                     if nodes[child_id].content == content),
                    None,
                )

        candidates = list(message_actions._task_candidates(
            Provider, by_id, "root", ["Inbox", "Done", "Recurring"], "Done", "Recurring",
        ))
        self.assertEqual(candidates, [(task, ["Inbox", "Group"])])

    def test_message_route_uses_source_tag_or_unique_id_pattern(self):
        routes = [
            {"route": "admin", "source_tag": "#admin"},
            {"route": "personal", "message_id_pattern": r"[A-Za-z0-9_-]+"},
        ]
        self.assertEqual(
            message_actions._route_for_message_id("opaque-id", "Task #admin", routes),
            "admin",
        )
        self.assertEqual(
            message_actions._route_for_message_id("opaque-id", "Task", routes),
            "personal",
        )
        self.assertIsNone(message_actions._route_for_message_id("bad::id", "Task", routes))

    def test_delete_action_calls_messages_via_hub_then_deletes_task(self):
        task = SimpleNamespace(
            id="task-1", content="Newsletter #x", note="[msg:opaque-id]", children=[],
        )
        by_id = {"task-1": task}
        config = {"tags": ["#x"], "message_action": "delete", "task_action": "delete"}
        routes = [{"route": "mail", "message_id_pattern": r"opaque-id"}]
        with patch.object(
            message_actions.tasks_cli, "extract_message_ids", return_value=["opaque-id"],
        ), patch.object(
            message_actions, "request_hub_capability", return_value={"deleted": True},
        ) as request, patch.object(
            message_actions.tasks_cli, "delete_task",
        ) as delete_task:
            self.assertTrue(message_actions._run_action(
                "jems", "personal", task, "delete", config, routes, by_id,
                commit=True,
            ))
        request.assert_called_once_with(
            "jems", "tasks", "messages.delete_message", {"message_id": "opaque-id"},
            route="mail",
        )
        delete_task.assert_called_once_with("jems", "personal", "task-1")

    def test_delete_action_does_not_delete_task_when_message_delete_fails(self):
        task = SimpleNamespace(
            id="task-1", content="Newsletter #x", note="[msg:opaque-id]", children=[],
        )
        with patch.object(
            message_actions.tasks_cli, "extract_message_ids", return_value=["opaque-id"],
        ), patch.object(
            message_actions, "request_hub_capability", return_value={"deleted": False},
        ), patch.object(
            message_actions.tasks_cli, "delete_task",
        ) as delete_task:
            with self.assertRaises(message_actions.HubRequestError) as raised:
                message_actions._run_action(
                    "jems", "personal", task, "delete_immediately",
                    {"message_action": "delete", "task_action": "delete"},
                    [{"route": "mail", "message_id_pattern": r"opaque-id"}],
                    {"task-1": task}, commit=True,
                )
        self.assertEqual(raised.exception.code, "MESSAGE_NOT_DELETED")
        delete_task.assert_not_called()

    def test_unsubscribe_action_records_link_removes_tag_and_moves_task(self):
        task = SimpleNamespace(
            id="task-1", content="Newsletter #u", note="#personal [msg:id]", children=[],
        )
        routes = [{"route": "mail", "source_tag": "#personal"}]
        with patch.object(
            message_actions.tasks_cli, "extract_message_ids", return_value=["id"],
        ), patch.object(
            message_actions, "request_hub_capability",
            return_value={
                "unsubscribed": False, "outcome_unknown": False, "manual_required": True,
                "url": "https://example.test/unsubscribe", "mailto": None, "one_click": False,
            },
        ) as request, patch.object(
            message_actions.tasks_cli, "update_task",
        ) as update_task, patch.object(
            message_actions.tasks_cli, "move_task_to_bucket",
        ) as move_task:
            self.assertTrue(message_actions._run_action(
                "jems", "personal", task, "unsubscribe",
                {
                    "message_action": "unsubscribe",
                    "task_action": "move",
                    "tags": ["#u"],
                    "move_to_bucket": "Doing",
                },
                routes, {"task-1": task}, commit=True,
            ))
        request.assert_called_once_with(
            "jems", "tasks", "messages.unsubscribe", {"message_id": "id", "commit": True},
            route="mail",
        )
        update_task.assert_any_call(
            "jems", "personal", "task-1",
            append_note="Unsubscribe manually: https://example.test/unsubscribe",
        )
        update_task.assert_any_call("jems", "personal", "task-1", title="Newsletter")
        move_task.assert_called_once_with("jems", "personal", "task-1", "Doing")

    def test_dry_run_does_not_call_messages_or_mutate_tasks(self):
        task = SimpleNamespace(
            id="task-1", content="Newsletter #d", note="#personal [msg:id]", children=[],
        )
        with patch.object(
            message_actions.tasks_cli, "extract_message_ids", return_value=["id"],
        ), patch.object(message_actions, "request_hub_capability") as request, patch.object(
            message_actions.tasks_cli, "delete_task",
        ) as delete_task:
            self.assertTrue(message_actions._run_action(
                "jems", "personal", task, "delete",
                {"message_action": "delete", "task_action": "delete"},
                [{"route": "mail", "source_tag": "#personal"}],
                {"task-1": task}, commit=False,
            ))
        request.assert_not_called()
        delete_task.assert_not_called()

    def test_move_action_moves_task_then_message_before_marking_complete(self):
        task = SimpleNamespace(
            id="task-1", content="Remove #d", note="#admin [msg:id]", children=[],
        )
        calls = Mock()
        with patch.object(message_actions.tasks_cli, "move_task_to_bucket") as move_task, \
             patch.object(
                 message_actions, "request_hub_capability", return_value={"moved": True},
             ) as request, \
             patch.object(message_actions.tasks_cli, "update_task") as update_task:
            calls.attach_mock(move_task, "move_task")
            calls.attach_mock(request, "request")
            calls.attach_mock(update_task, "update_task")
            self.assertTrue(message_actions._run_action(
                "example", "registrar", task, "delete",
                {
                    "message_action": "move",
                    "message_destination": "deleteditems",
                    "task_action": "move",
                    "move_to_bucket": "To Delete",
                },
                [{"route": "admin", "source_tag": "#admin"}],
                {"task-1": task}, commit=True,
            ))
        self.assertEqual(calls.mock_calls, [
            call.move_task("example", "registrar", "task-1", "To Delete"),
            call.request(
                "example", "tasks", "messages.move_message",
                {"message_id": "id", "destination": "deleteditems"}, route="admin",
            ),
            call.update_task("example", "registrar", "task-1", append_note="[task-action:delete]"),
        ])


if __name__ == "__main__":
    unittest.main()
