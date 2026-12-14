import unittest
from unittest.mock import patch

import hub_requests


class TestHubRequests(unittest.TestCase):
    def test_sends_logical_route_and_returns_validated_result(self):
        def handle(request):
            return {
                "protocol": "jems.response.v1",
                "request_id": request["request_id"],
                "status": "succeeded",
                "result": {"messages": []},
            }

        with patch.object(hub_requests.request_broker, "handle_request", side_effect=handle) as handle_request:
            result = hub_requests.request_hub_capability(
                "jems", "messages.sweep_messages", "go_personal_mail",
                {"folder": ["INBOX"], "unread_only": False, "top": 5},
            )
        self.assertEqual(result, {"messages": []})
        request = handle_request.call_args.args[0]
        self.assertEqual(request["caller"], "go")
        self.assertEqual(request["route"], "go_personal_mail")
        self.assertNotIn("target_instance", request)

    def test_request_payload_carries_non_latin1_characters(self):
        """Regression guard: a genuine message note can contain a character like U+22C5 - now an in-process call, so there's no pipe encoding to worry about, but the real Unicode value must still survive into the envelope unchanged."""
        def handle(request):
            self.assertEqual(request["input"]["note"], "⋅")
            return {
                "protocol": "jems.response.v1",
                "request_id": request["request_id"],
                "status": "succeeded",
                "result": {"task_id": "t1"},
            }

        with patch.object(hub_requests.request_broker, "handle_request", side_effect=handle):
            hub_requests.request_hub_capability(
                "jems", "tasks.add_task", "go_work_tasks", {"note": "⋅"},
            )

    def test_rejected_request_surfaces_structured_hub_error(self):
        def handle(request):
            return {
                "protocol": "jems.response.v1",
                "request_id": request["request_id"],
                "status": "rejected",
                "error": {"code": "ROUTE_NOT_CONFIGURED", "message": "Alias unavailable."},
            }

        with patch.object(hub_requests.request_broker, "handle_request", side_effect=handle):
            with self.assertRaisesRegex(hub_requests.HubRequestError, "ROUTE_NOT_CONFIGURED"):
                hub_requests.request_hub_capability(
                    "jems", "messages.sweep_messages", "missing", {},
                )


if __name__ == "__main__":
    unittest.main()
