"""Offline tests for request validation and JSON-stdio dispatch."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import request_broker

# Two contract tests run a sibling tool's real request_handler.py; skip them
# when that sibling checkout isn't next to this repo (e.g. a hub-only clone).
JEMS_ROOT = Path(__file__).resolve().parents[2]
TASKS_HANDLER = JEMS_ROOT / "tools" / "tasks" / "request_handler.py"
MESSAGES_HANDLER = JEMS_ROOT / "tools" / "messages" / "request_handler.py"


class TestRequestBroker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clients_root = self.root / "clients"
        self.jems_root = self.root / "jems"
        self.handler = self.jems_root / "tools" / "messages" / "request_handler.py"
        self.handler.parent.mkdir(parents=True)
        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(
            json.dumps({
                "protocol": "jems.request.v1",
                "capabilities": [{
                    "name": "messages.create_draft",
                    "target_tool": "messages",
                    "input_schema": {
                        "type": "object",
                        "required": ["to", "subject", "body"],
                        "properties": {
                            "to": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                            "subject": {"type": "string"},
                            "body": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                }, {
                    "name": "messages.create_reply_draft",
                    "target_tool": "messages",
                    "input_schema": {
                        "type": "object",
                        "required": ["message_id", "comment"],
                        "properties": {
                            "message_id": {"type": "string", "minLength": 1},
                            "comment": {"type": "string"},
                            "signature_profile": {"type": "string", "minLength": 1},
                            "to": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                            "cc": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                        },
                        "additionalProperties": False,
                    },
                }],
            }),
            encoding="utf-8",
        )
        self.route = {
            "enabled": True,
            "target_tool": "messages",
            "target_instance": "admin",
            "allowed_callers": ["register"],
        }
        self.config_path = self.clients_root / "example" / "jems.json"
        self.config_path.parent.mkdir(parents=True)
        self._write_config()
        self.request = {
            "protocol": "jems.request.v1",
            "request_id": "request-1",
            "client": "example",
            "caller": "register",
            "capability": "messages.create_draft",
            "input": {
                "to": ["registrant@example.invalid"],
                "subject": "Follow-up",
                "body": "Draft text.",
            },
        }

    def _write_config(self, route=None):
        self.config_path.write_text(json.dumps({
            "tools": {"messages": {"instances": {"admin": {"connector": "outlook"}}}},
            "tool_requests": {
                "messages.create_draft": self.route if route is None else route,
                "messages.create_reply_draft": self.route,
            },
        }), encoding="utf-8")

    def _handle(self, request=None):
        return request_broker.handle_request(
            self.request if request is None else request,
            manifest_path=self.manifest,
            clients_root=self.clients_root,
            jems_root=self.jems_root,
        )

    def test_valid_request_dispatches_json_stdio_and_passes_resolved_instance_out_of_band(self):
        self.handler.write_text(
            "import json, os, sys\n"
            "request = json.load(sys.stdin)\n"
            "response = {'protocol': 'jems.response.v1', 'request_id': request['request_id'], "
            "'status': 'succeeded', 'result': {"
            "'draft_id': os.environ['JEMS_REQUEST_TARGET_INSTANCE'], "
            "'active_client': os.environ['JEMS_ACTIVE_CLIENT']}}\n"
            "print(json.dumps(response))\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"JEMS_ACTIVE_CLIENT": "jems"}):
            response = self._handle()
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["request_id"], "request-1")
        self.assertEqual(response["result"], {"draft_id": "admin", "active_client": "example"})

    def test_logical_route_alias_is_resolved_before_dispatch(self):
        self.handler.write_text(
            "import json, os, sys\n"
            "request = json.load(sys.stdin)\n"
            "response = {'protocol': 'jems.response.v1', 'request_id': request['request_id'], "
            "'status': 'succeeded', 'result': {'draft_id': os.environ['JEMS_REQUEST_TARGET_INSTANCE']}}\n"
            "print(json.dumps(response))\n",
            encoding="utf-8",
        )
        self._write_config({
            "enabled": True,
            "target_tool": "messages",
            "target_routes": {"personal_mail": "admin"},
            "allowed_callers": ["register"],
        })
        response = self._handle({**self.request, "route": "personal_mail"})
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"draft_id": "admin"})

    def test_unknown_logical_route_is_rejected_without_dispatch(self):
        self._write_config({
            "enabled": True,
            "target_tool": "messages",
            "target_routes": {"personal_mail": "admin"},
            "allowed_callers": ["register"],
        })
        response = self._handle({**self.request, "route": "other"})
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["error"]["code"], "ROUTE_NOT_CONFIGURED")

    @unittest.skipUnless(TASKS_HANDLER.exists(), "sibling jems-tasks checkout not found")
    def test_task_handler_dispatch_uses_hub_resolved_alias(self):
        task_capability = {
            "name": "tasks.resurface_task",
            "target_tool": "tasks",
            "input_schema": {
                "type": "object",
                "required": ["task_id", "bucket"],
                "properties": {
                    "task_id": {"type": "string", "minLength": 1},
                    "bucket": {"type": "string", "minLength": 1},
                },
                "additionalProperties": False,
            },
        }
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest["capabilities"].append(task_capability)
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tools"]["tasks"] = {"instances": {"personal": {"connector": "dynalist"}}}
        config["tool_requests"]["tasks.resurface_task"] = {
            "enabled": True,
            "target_tool": "tasks",
            "target_routes": {"go_personal_tasks": "personal"},
            "allowed_callers": ["go"],
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

        task_handler_path = self.jems_root / "tools" / "tasks" / "request_handler.py"
        task_handler_path.parent.mkdir(parents=True)
        task_handler_path.touch()
        real_handler = TASKS_HANDLER
        move_task = Mock()
        fake_cli = ModuleType("cli")
        fake_cli.move_task_to_bucket = move_task
        request = {
            **self.request,
            "caller": "go",
            "capability": "tasks.resurface_task",
            "route": "go_personal_tasks",
            "input": {"task_id": "task-1", "bucket": "Inbox"},
        }

        def dispatch(argv, **kwargs):
            with patch.dict(sys.modules, {"cli": fake_cli}), \
                 patch.dict(os.environ, {
                     request_broker.TARGET_INSTANCE_ENV: kwargs["env"][request_broker.TARGET_INSTANCE_ENV],
                 }):
                target = runpy.run_path(str(real_handler), run_name="tasks_handler_broker_test")
                response = target["handle_request"](json.loads(kwargs["input"]))
            return SimpleNamespace(returncode=0, stdout=json.dumps(response), stderr="")

        with patch.object(request_broker.subprocess, "run", side_effect=dispatch):
            response = self._handle(request)
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"moved": True})
        move_task.assert_called_once_with("example", "personal", "task-1", "Inbox")

    def test_bad_envelope_is_rejected_without_dispatch(self):
        response = self._handle({**self.request, "shell": "arbitrary"})
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["error"]["code"], "INVALID_ENVELOPE")

    def test_unknown_capability_is_rejected(self):
        response = self._handle({**self.request, "capability": "messages.send"})
        self.assertEqual(response["error"]["code"], "UNKNOWN_CAPABILITY")

    def test_invalid_input_is_rejected(self):
        response = self._handle({**self.request, "input": {**self.request["input"], "instance": "arbitrary"}})
        self.assertEqual(response["error"]["code"], "INVALID_INPUT")

    def test_disabled_route_is_rejected(self):
        self._write_config({**self.route, "enabled": False})
        response = self._handle()
        self.assertEqual(response["error"]["code"], "CAPABILITY_DISABLED")

    def test_missing_handler_fails_without_leaking_target_configuration(self):
        response = self._handle()
        self.assertEqual(response["status"], "failed")
        self.assertEqual(response["error"]["code"], "TARGET_HANDLER_UNAVAILABLE")

    def test_target_process_failure_includes_redacted_last_stderr_line(self):
        self.handler.write_text(
            "import sys\n"
            "print('Traceback (most recent call last):', file=sys.stderr)\n"
            "print('RuntimeError: failed with secret-value', file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"DYNALIST_TOKEN": "secret-value"}):
            response = self._handle()
        self.assertEqual(response["error"]["code"], "TARGET_PROCESS_FAILED")
        self.assertEqual(
            response["error"]["message"],
            "The target request handler failed (RuntimeError: failed with [REDACTED]).",
        )

    def test_target_diagnostic_redacts_drive_folder_ids(self):
        self.handler.write_text(
            "import sys\n"
            "print('GoogleDriveError: parent 1AbCdEf_gh-123', file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"GOOGLE_DRIVE_FOLDER_ID_EXAMPLE": "1AbCdEf_gh-123"}):
            response = self._handle()
        self.assertEqual(
            response["error"]["message"],
            "The target request handler failed (GoogleDriveError: parent [REDACTED]).",
        )

    def test_target_process_failure_uses_stdout_when_stderr_is_empty(self):
        self.handler.write_text(
            "import sys\n"
            "print('RuntimeError: target diagnostic')\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        response = self._handle()
        self.assertEqual(
            response["error"]["message"],
            "The target request handler failed (RuntimeError: target diagnostic).",
        )

    def test_target_process_failure_reports_exit_code_when_no_output(self):
        self.handler.write_text("raise SystemExit(7)\n", encoding="utf-8")
        response = self._handle()
        self.assertEqual(
            response["error"]["message"],
            "The target request handler failed (exit code 7; no diagnostic output).",
        )

    def test_rejected_response_includes_redacted_stderr_diagnostic(self):
        self.handler.write_text(
            "import sys, json\n"
            "print('contacts request failed: ConnectorError: secret-value not set', file=sys.stderr)\n"
            "print(json.dumps({\n"
            "    'protocol': 'jems.response.v1', 'request_id': 'request-1',\n"
            "    'status': 'rejected',\n"
            "    'error': {'code': 'OPERATION_FAILED', 'message': 'The contacts operation failed.', 'retryable': False},\n"
            "}))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"DYNALIST_TOKEN": "secret-value"}):
            response = self._handle()
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["error"]["code"], "OPERATION_FAILED")
        self.assertEqual(
            response["error"]["message"],
            "The contacts operation failed. (contacts request failed: ConnectorError: [REDACTED] not set)",
        )

    def test_rejected_response_without_stderr_keeps_original_message(self):
        """No diagnostic line printed - the original message passes
        through unchanged, not padded with an empty parenthetical."""
        self.handler.write_text(
            "import json\n"
            "print(json.dumps({\n"
            "    'protocol': 'jems.response.v1', 'request_id': 'request-1',\n"
            "    'status': 'rejected',\n"
            "    'error': {'code': 'INVALID_INPUT', 'message': 'Bad input.', 'retryable': False},\n"
            "}))\n",
            encoding="utf-8",
        )
        response = self._handle()
        self.assertEqual(response["error"]["message"], "Bad input.")

    def test_target_protocol_must_echo_request_id(self):
        self.handler.write_text(
            "print('{\"protocol\":\"jems.response.v1\",\"request_id\":\"other\","
            "\"status\":\"succeeded\",\"result\":{}}')\n",
            encoding="utf-8",
        )
        response = self._handle()
        self.assertEqual(response["error"]["code"], "TARGET_PROTOCOL_ERROR")

    def test_invalid_json_returns_single_shaped_protocol_error(self):
        response = request_broker.handle_json("{")
        self.assertEqual(response["status"], "rejected")
        self.assertIsNone(response["request_id"])
        self.assertEqual(response["error"]["code"], "INVALID_JSON")

    @unittest.skipUnless(MESSAGES_HANDLER.exists(), "sibling jems-messages checkout not found")
    def test_reply_pilot_broker_to_messages_handler_contract_without_mailbox_io(self):
        self.handler.touch()
        request = {
            **self.request,
            "capability": "messages.create_reply_draft",
            "input": {
                "message_id": "message-1",
                "comment": "Reply text.",
                "signature_profile": "administrator_full",
                "to": ["member@example.invalid"],
                "cc": ["registrar@example.invalid"],
            },
        }
        handler_path = MESSAGES_HANDLER
        create_reply = Mock(return_value="draft-42")
        fake_mail_ops = ModuleType("mail_ops")
        fake_mail_ops.create_reply_draft = create_reply
        fake_notification_templates = ModuleType("notification_templates")
        fake_notification_templates.NotificationTemplateError = Exception
        fake_notification_templates.render_notification = Mock()

        def dispatch(argv, **kwargs):
            with patch.dict(sys.modules, {
                "mail_ops": fake_mail_ops, "notification_templates": fake_notification_templates,
            }), \
                 patch.dict(os.environ, {request_broker.TARGET_INSTANCE_ENV: kwargs["env"][request_broker.TARGET_INSTANCE_ENV]}):
                target = runpy.run_path(str(handler_path), run_name="messages_handler_test")
                response = target["handle_request"](json.loads(kwargs["input"]))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(response),
                stderr="",
            )

        with patch.object(request_broker.subprocess, "run", side_effect=dispatch):
            response = self._handle(request)
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"draft_id": "draft-42"})
        create_reply.assert_called_once_with(
            "example", "admin", "message-1", "Reply text.",
            signature_profile="administrator_full",
            to_addresses=["member@example.invalid"],
            cc_addresses=["registrar@example.invalid"],
        )


class TestStreamingBroker(unittest.TestCase):
    """`"stream": true` capabilities: chunks to the caller's callback, then
    the same checked final response."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clients_root = self.root / "clients"
        self.jems_root = self.root / "jems"
        self.handler = self.jems_root / "tools" / "talk" / "request_handler.py"
        self.handler.parent.mkdir(parents=True)
        self.manifest = self.root / "manifest.json"
        schema = {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}},
                  "additionalProperties": False}
        self.manifest.write_text(json.dumps({"protocol": "jems.request.v1", "capabilities": [
            {"name": "talk.say", "target_tool": "talk", "effect": "read", "stream": True, "input_schema": schema},
            {"name": "talk.plain", "target_tool": "talk", "effect": "read", "input_schema": schema},
        ]}), encoding="utf-8")
        route = {"enabled": True, "target_tool": "talk", "target_instance": "main", "allowed_callers": ["aide"]}
        config = self.clients_root / "example" / "jems.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"tools": {"talk": {"instances": {"main": {}}}},
                                      "tool_requests": {"talk.say": route, "talk.plain": route}}), encoding="utf-8")
        self.request = {"protocol": "jems.request.v1", "request_id": "request-1", "client": "example",
                        "caller": "aide", "capability": "talk.say", "input": {"text": "hi"}}
        # A handler that streams three chunks when asked, else answers once.
        self.handler.write_text(
            "import json, os, sys\n"
            "request = json.load(sys.stdin)\n"
            "rid = request['request_id']\n"
            "final = {'protocol': 'jems.response.v1', 'request_id': rid, 'status': 'succeeded',"
            " 'result': {'text': 'one two three', 'streamed': os.environ.get('JEMS_STREAM')}}\n"
            "if os.environ.get('JEMS_STREAM') == 'jems.stream.v1':\n"
            "    for word in ('one ', 'two ', 'three'):\n"
            "        print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': rid, 'event': 'delta', 'text': word}),"
            " flush=True)\n"
            "    print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': rid, 'event': 'final', 'response': final}))\n"
            "else:\n"
            "    print(json.dumps(final))\n",
            encoding="utf-8")

    def _handle(self, request=None, on_event=None):
        return request_broker.handle_request(
            self.request if request is None else request, manifest_path=self.manifest,
            clients_root=self.clients_root, jems_root=self.jems_root, on_event=on_event)

    def test_chunks_reach_the_callback_and_the_final_response_is_returned(self):
        events = []
        response = self._handle(on_event=events.append)
        self.assertEqual(response["status"], "succeeded")
        self.assertEqual(response["result"], {"text": "one two three", "streamed": "jems.stream.v1"})
        self.assertEqual(events, [{"event": "delta", "text": "one "}, {"event": "delta", "text": "two "},
                                  {"event": "delta", "text": "three"}])

    def test_a_caller_without_a_callback_gets_the_plain_response(self):
        response = self._handle()
        self.assertEqual(response["result"], {"text": "one two three", "streamed": None})

    def test_a_capability_not_marked_stream_ignores_the_callback(self):
        events = []
        response = self._handle({**self.request, "capability": "talk.plain"}, on_event=events.append)
        self.assertEqual(response["result"]["streamed"], None)
        self.assertEqual(events, [])

    def test_a_handler_that_ignores_streaming_still_answers(self):
        self.handler.write_text(
            "import json, sys\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'protocol': 'jems.response.v1', 'request_id': request['request_id'],"
            " 'status': 'succeeded', 'result': {'ok': True}}))\n", encoding="utf-8")
        events = []
        response = self._handle(on_event=events.append)
        self.assertEqual(response["result"], {"ok": True})
        self.assertEqual(events, [])

    def test_the_caller_stopping_stops_the_target(self):
        self.handler.write_text(
            "import json, sys, time\nrequest = json.load(sys.stdin)\nrid = request['request_id']\n"
            "try:\n"
            "    for n in range(200):\n"
            "        print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': rid, 'event': 'delta',"
            " 'text': str(n)}), flush=True)\n"
            "        time.sleep(0.05)\n"
            "except BrokenPipeError:\n"
            "    sys.exit(3)\n", encoding="utf-8")

        def stop(event):
            raise RuntimeError("closed")

        started = time.monotonic()
        response = self._handle(on_event=stop)
        self.assertEqual(response["error"]["code"], "STREAM_CANCELLED")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_bad_line_is_a_protocol_error(self):
        self.handler.write_text(
            "import json, sys\nrequest = json.load(sys.stdin)\nprint('not json')\n", encoding="utf-8")
        response = self._handle(on_event=lambda event: None)
        self.assertEqual(response["error"]["code"], "TARGET_PROTOCOL_ERROR")

    def test_a_chunk_for_another_request_is_a_protocol_error(self):
        self.handler.write_text(
            "import json, sys\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': 'other', 'event': 'delta', 'text': 'x'}))\n",
            encoding="utf-8")
        response = self._handle(on_event=lambda event: None)
        self.assertEqual(response["error"]["code"], "TARGET_PROTOCOL_ERROR")

    def test_no_final_line_is_a_protocol_error(self):
        self.handler.write_text(
            "import json, sys\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': request['request_id'],"
            " 'event': 'delta', 'text': 'x'}))\n", encoding="utf-8")
        events = []
        response = self._handle(on_event=events.append)
        self.assertEqual(response["error"]["code"], "TARGET_PROTOCOL_ERROR")
        self.assertEqual(events, [{"event": "delta", "text": "x"}])

    def test_the_timeout_still_applies(self):
        self.handler.write_text(
            "import json, sys, time\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': request['request_id'],"
            " 'event': 'delta', 'text': 'x'}), flush=True)\ntime.sleep(30)\n", encoding="utf-8")
        with patch.object(request_broker, "TARGET_TIMEOUT_SECONDS", 1):
            response = self._handle(on_event=lambda event: None)
        self.assertEqual(response["error"]["code"], "TARGET_TIMEOUT")

    def test_a_crash_reports_its_diagnostic(self):
        self.handler.write_text(
            "import sys\nprint('RuntimeError: broke', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
        response = self._handle(on_event=lambda event: None)
        self.assertEqual(response["error"]["code"], "TARGET_PROCESS_FAILED")
        self.assertIn("RuntimeError: broke", response["error"]["message"])

    def test_audit_capture_records_the_final_response(self):
        recorded = []
        with patch.object(request_broker.audit_capture, "capture_settings", return_value={"instance": "main"}), \
                patch.object(request_broker.audit_capture, "capture_mode", return_value="all"), \
                patch.object(request_broker, "_record_audit",
                             side_effect=lambda root, envelope, capability, route, response, *rest: recorded.append(response)):
            response = self._handle(on_event=lambda event: None)
        self.assertEqual(recorded, [response])
        self.assertEqual(response["status"], "succeeded")


class TestStreamWriter(unittest.TestCase):
    def test_writes_lines_the_broker_reads(self):
        import io
        from shared.broker import stream_protocol
        out = io.StringIO()
        writer = stream_protocol.StreamWriter.from_env("r-1", {"JEMS_STREAM": "jems.stream.v1"}, out)
        writer.delta("a" * (stream_protocol.MAX_DELTA_CHARS + 1))
        writer.delta("")
        writer.final({"protocol": "jems.response.v1", "request_id": "r-1", "status": "succeeded", "result": {}})
        events = [stream_protocol.parse_line(line, "r-1") for line in out.getvalue().splitlines()]
        self.assertEqual([e["event"] for e in events], ["delta", "delta", "final"])
        self.assertEqual(len(events[0]["text"]) + len(events[1]["text"]), stream_protocol.MAX_DELTA_CHARS + 1)

    def test_no_writer_unless_the_broker_asked(self):
        from shared.broker import stream_protocol
        self.assertIsNone(stream_protocol.StreamWriter.from_env("r-1", {}))

    def test_a_closed_reader_raises_stream_closed(self):
        from shared.broker import stream_protocol

        class Closed:
            def write(self, text):
                raise BrokenPipeError()

            def flush(self):
                pass

        with self.assertRaises(stream_protocol.StreamClosed):
            stream_protocol.StreamWriter("r-1", Closed()).delta("x")


class TestTimingLog(unittest.TestCase):
    """JEMS_HUB_TIMING_LOG lines from handlers running side by side are all
    kept: on Windows an unlocked append from several processes at once
    loses or mixes lines."""

    WRITER = (
        "import sys\n"
        "sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
        "import request_broker\n"
        "for n in range(int(sys.argv[4])):\n"
        "    request_broker._note_timing(sys.argv[3], {'writer': int(sys.argv[5]), 'n': n, 'pad': 'x' * 300})\n"
    )

    def test_lines_from_processes_writing_at_once_are_all_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "hub.log"
            broker_dir = str(Path(__file__).resolve().parent)
            writers, lines = 6, 150
            procs = [subprocess.Popen([sys.executable, "-c", self.WRITER, broker_dir, str(JEMS_ROOT), str(log),
                                       str(lines), str(w)]) for w in range(writers)]
            for proc in procs:
                self.assertEqual(proc.wait(timeout=120), 0)
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sorted((r["writer"], r["n"]) for r in rows),
                             [(w, n) for w in range(writers) for n in range(lines)])

    def test_an_unwritable_log_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hub.log"
            folder.mkdir()  # a folder where the log should be: opening it fails
            request_broker._note_timing(str(folder), {"n": 1})
            self.assertEqual(list(folder.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
