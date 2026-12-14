"""The persistent #hub worker (hub_worker.py) against real worker processes
on a throwaway clients root: each request in its own process with exactly
the environment it was sent, nothing kept between requests, streaming,
timeouts, stopping, recycling, a crash, and the broker's fallback.

Linux and macOS only (fork and Unix sockets); skipped elsewhere."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from shared.broker import hub_worker, request_broker

WORKER = Path(hub_worker.__file__).resolve()
POSIX = hasattr(os, "fork") and hasattr(hub_worker.socket, "AF_UNIX")


def _wait_for(check, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return None


@unittest.skipUnless(POSIX, "needs fork and Unix sockets")
class WorkerCase(unittest.TestCase):
    extra_env: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "clients"
        (self.root / "example").mkdir(parents=True)
        (self.root / "example" / "jems.json").write_text("{}", encoding="utf-8")
        self.env = {"JEMS_HUB_WORKER": "on", "JEMS_HUB_WORKER_DIR": str(self.dir / "run"),
                    "JEMS_CLIENTS_ROOT": str(self.root), "JEMS_HUB_WORKER_CHECK_SECONDS": "0.2", **self.extra_env}
        patcher = patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # A secret in the starter's environment, which no worker may keep.
        start_env = {**os.environ, "EXAMPLE_API_KEY": "invented-secret-value"}
        start_env.pop("PYTHONPATH", None)
        self.server = subprocess.Popen([sys.executable, str(WORKER), "serve", "--client", "example"], env=start_env)
        self.addCleanup(self._stop_server)
        self.assertTrue(_wait_for(lambda: hub_worker.ping("example")), "the worker did not start")

    def worker_pid(self) -> int:
        status = hub_worker.ping("example")
        self.assertIsNotNone(status, "no worker answered")
        assert status is not None
        return int(status["pid"])

    def _stop_server(self):
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(5)
            except subprocess.TimeoutExpired:
                self.server.kill()

    def script(self, name, source):
        path = self.dir / name
        path.write_text(source, encoding="utf-8")
        return str(path)

    def run_script(self, path, env=None, stdin="", timeout=10, argv=None):
        process = hub_worker.WorkerProcess("example", path, str(self.dir), env or {"PATH": os.environ.get("PATH", "")},
                                           argv)
        out, err = process.communicate(stdin, timeout=timeout)
        return process.returncode, out, err


class IsolationTests(WorkerCase):
    def test_a_request_sees_exactly_the_environment_it_was_sent(self):
        path = self.script("env.py", "import json, os\nprint(json.dumps(dict(os.environ)))\n")
        code, out, _ = self.run_script(path, env={"ONLY_THIS": "1"})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"ONLY_THIS": "1", "JEMS_HUB_WORKER_CLIENT": "example"})

    def test_the_worker_never_holds_the_starters_secrets(self):
        pid = self.worker_pid()
        environ = Path(f"/proc/{pid}/environ")
        if not environ.exists():
            self.skipTest("no /proc")
        self.assertNotIn(b"invented-secret-value", environ.read_bytes())
        path = self.script("self.py", "print(open('/proc/self/environ','rb').read().count(b'invented-secret-value'))\n")
        self.assertEqual(self.run_script(path)[1].strip(), "0")

    def test_nothing_survives_a_request(self):
        path = self.script("leak.py", (
            "import os, sys, types\n"
            "seen = [hasattr(sys.modules.get('leaky'), 'value'), 'LEAK' in os.environ]\n"
            "sys.modules['leaky'] = types.SimpleNamespace(value=1)\n"
            "os.environ['LEAK'] = 'secret'\n"
            "print(seen)\n"))
        self.assertEqual(self.run_script(path)[1].strip(), "[False, False]")
        self.assertEqual(self.run_script(path)[1].strip(), "[False, False]")

    def test_each_request_is_its_own_process(self):
        path = self.script("pid.py", "import os\nprint(os.getpid())\n")
        first, second = self.run_script(path)[1], self.run_script(path)[1]
        self.assertNotEqual(first, second)
        self.assertNotEqual(int(first), self.worker_pid())


class ContractTests(WorkerCase):
    def test_stdin_argv_cwd_stderr_and_exit_code(self):
        path = self.script("io.py", (
            "import json, os, sys\n"
            "print(json.dumps({'in': sys.stdin.read(), 'argv': sys.argv[1:], 'cwd': os.getcwd()}))\n"
            "print('diagnostic', file=sys.stderr)\n"
            "sys.exit(3)\n"))
        code, out, err = self.run_script(path, stdin="hello", argv=["--x", "1"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out), {"in": "hello", "argv": ["--x", "1"], "cwd": str(self.dir)})
        self.assertEqual(err, "diagnostic\n")

    def test_an_uncaught_exception_is_exit_1_with_its_traceback(self):
        path = self.script("boom.py", "raise RuntimeError('broke')\n")
        code, _, err = self.run_script(path)
        self.assertEqual(code, 1)
        self.assertIn("RuntimeError: broke", err)

    def test_lines_stream_as_they_are_written(self):
        path = self.script("stream.py", (
            "import sys, time\n"
            "for n in range(3):\n"
            "    print(n, flush=True)\n"
            "    time.sleep(0.3)\n"))
        process = hub_worker.WorkerProcess("example", path, str(self.dir), {})
        process.stdin.close()
        started = time.monotonic()
        first = process.stdout.readline()
        self.assertEqual(first, "0\n")
        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(process.stdout.read(), "1\n2\n")
        self.assertEqual(process.wait(5), 0)

    def test_a_timeout_kills_the_request(self):
        path = self.script("slow.py", "import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(30)\n")
        process = hub_worker.WorkerProcess("example", path, str(self.dir), {})
        with self.assertRaises(subprocess.TimeoutExpired):
            process.communicate("", timeout=0.5)
        self.assertTrue(_wait_for(lambda: not _alive(process.pid), 5))

    def test_a_caller_that_goes_away_stops_the_request(self):
        path = self.script("slow2.py", "import time\ntime.sleep(30)\n")
        process = hub_worker.WorkerProcess("example", path, str(self.dir), {})
        process._sock.close()
        self.assertTrue(_wait_for(lambda: not _alive(process.pid), 5))


class LifecycleTests(WorkerCase):
    extra_env = {"JEMS_HUB_WORKER_MAX_REQUESTS": "3"}

    def test_recycles_after_max_requests(self):
        path = self.script("ok.py", "print('ok')\n")
        for _ in range(3):
            self.assertEqual(self.run_script(path)[1], "ok\n")
        self.assertIsNotNone(_wait_for(lambda: self.server.poll() is not None, 5))
        with self.assertRaises(hub_worker.WorkerUnavailable):
            hub_worker.WorkerProcess("example", path, str(self.dir), {})

    def test_recycles_when_config_changes(self):
        path = self.script("ok.py", "print('ok')\n")
        self.assertEqual(self.run_script(path)[1], "ok\n")
        config = self.root / "example" / "jems.json"
        later = time.time() + 5
        os.utime(config, (later, later))
        time.sleep(0.3)
        with self.assertRaises(hub_worker.WorkerUnavailable):
            hub_worker.WorkerProcess("example", path, str(self.dir), {})
        self.assertIsNotNone(_wait_for(lambda: self.server.poll() is not None, 5))

    def test_a_crashed_worker_leaves_callers_to_fall_back(self):
        os.kill(self.worker_pid(), signal.SIGKILL)
        self.server.wait(5)
        self.assertIsNone(hub_worker.ping("example"))
        with self.assertRaises(hub_worker.WorkerUnavailable):
            hub_worker.WorkerProcess("example", self.script("ok.py", "print(1)\n"), str(self.dir), {})

    def test_start_replaces_a_stale_socket(self):
        os.kill(self.worker_pid(), signal.SIGKILL)
        self.server.wait(5)
        self.assertTrue(hub_worker.socket_path("example").exists())  # stale
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        subprocess.run([sys.executable, str(WORKER), "start", "--client", "example"], env=env, check=True, timeout=10)
        self.assertTrue(_wait_for(lambda: hub_worker.ping("example")))
        os.kill(self.worker_pid(), signal.SIGTERM)


class BrokerTests(WorkerCase):
    """The broker runs targets in the worker when it answers, with the
    same contract, and falls back to a subprocess when it does not."""

    def setUp(self):
        super().setUp()
        self.jems_root = self.dir / "jems"
        handler = self.jems_root / "tools" / "talk" / "request_handler.py"
        handler.parent.mkdir(parents=True)
        handler.write_text(
            "import json, os, sys\n"
            "request = json.load(sys.stdin)\n"
            "rid = request['request_id']\n"
            "final = {'protocol': 'jems.response.v1', 'request_id': rid, 'status': 'succeeded',"
            " 'result': {'worker': os.environ.get('JEMS_HUB_WORKER_CLIENT'),"
            " 'instance': os.environ.get('JEMS_REQUEST_TARGET_INSTANCE')}}\n"
            "if os.environ.get('JEMS_STREAM') == 'jems.stream.v1':\n"
            "    for word in ('one ', 'two'):\n"
            "        print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': rid, 'event': 'delta',"
            " 'text': word}), flush=True)\n"
            "    print(json.dumps({'protocol': 'jems.stream.v1', 'request_id': rid, 'event': 'final',"
            " 'response': final}))\n"
            "else:\n"
            "    print(json.dumps(final))\n", encoding="utf-8")
        self.manifest = self.dir / "manifest.json"
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        self.manifest.write_text(json.dumps({"protocol": "jems.request.v1", "capabilities": [
            {"name": "talk.say", "target_tool": "talk", "effect": "read", "stream": True, "input_schema": schema}]}),
            encoding="utf-8")
        route = {"enabled": True, "target_tool": "talk", "target_instance": "main", "allowed_callers": ["webapp"]}
        (self.root / "example" / "jems.json").write_text(json.dumps({
            "tools": {"talk": {"instances": {"main": {}}}}, "tool_requests": {"talk.say": route}}), encoding="utf-8")
        time.sleep(0.3)  # the config change above recycles the worker started by WorkerCase
        self._stop_server()
        start_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        self.server = subprocess.Popen([sys.executable, str(WORKER), "serve", "--client", "example"], env=start_env)
        self.assertTrue(_wait_for(lambda: hub_worker.ping("example")))
        self.request = {"protocol": "jems.request.v1", "request_id": "r-1", "client": "example", "caller": "webapp",
                        "capability": "talk.say", "input": {}}

    def handle(self, **kwargs):
        return request_broker.handle_request(self.request, manifest_path=self.manifest, clients_root=self.root,
                                             jems_root=self.jems_root, **kwargs)

    def test_a_target_runs_in_the_worker(self):
        response = self.handle()
        self.assertEqual(response["result"], {"worker": "example", "instance": "main"})

    def test_a_streaming_target_streams_from_the_worker(self):
        events = []
        response = self.handle(on_event=events.append)
        self.assertEqual(response["result"]["worker"], "example")
        self.assertEqual([e["text"] for e in events], ["one ", "two"])

    def test_without_a_worker_the_broker_uses_a_subprocess(self):
        self._stop_server()
        _wait_for(lambda: hub_worker.ping("example") is None)
        response = self.handle()
        self.assertEqual(response["result"], {"worker": None, "instance": "main"})

    def test_off_means_a_subprocess_even_with_a_worker_running(self):
        with patch.dict(os.environ, {"JEMS_HUB_WORKER": "off"}):
            self.assertEqual(self.handle()["result"]["worker"], None)


class TimeoutTests(WorkerCase):
    def test_a_missing_timeout_never_means_forever(self):
        self.assertEqual(hub_worker.resolve_timeout(None), hub_worker.DEFAULT_WAIT_SECONDS)
        self.assertEqual(hub_worker.resolve_timeout(0), hub_worker.DEFAULT_WAIT_SECONDS)
        self.assertEqual(hub_worker.resolve_timeout(2), 2.0)
        path = self.script("slow.py", "import time\ntime.sleep(30)\n")
        with patch.object(hub_worker, "DEFAULT_WAIT_SECONDS", 0.5):
            process = hub_worker.WorkerProcess("example", path, str(self.dir), {})
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                process.wait()
            self.assertLess(time.monotonic() - started, 3)
            self.assertTrue(_wait_for(lambda: not _alive(process.pid), 5))
            other = hub_worker.WorkerProcess("example", path, str(self.dir), {})
            with self.assertRaises(subprocess.TimeoutExpired):
                other.communicate("")
            self.assertTrue(_wait_for(lambda: not _alive(other.pid), 5))

    def test_wait_returns_an_int_even_when_the_worker_vanishes(self):
        path = self.script("slow.py", "import time\ntime.sleep(30)\n")
        process = hub_worker.WorkerProcess("example", path, str(self.dir), {})
        process.kill()
        self.assertIsInstance(process.wait(5), int)


@unittest.skipUnless(POSIX, "needs fork and Unix sockets")
class SilentWorkerTests(unittest.TestCase):
    """A worker that accepts connections and never answers."""

    def setUp(self):
        import socket
        import threading
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        run = self.dir / "run"
        run.mkdir(mode=0o700)
        patcher = patch.dict(os.environ, {"JEMS_HUB_WORKER": "on", "JEMS_HUB_WORKER_DIR": str(run)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(hub_worker.socket_path("example")))
        self.listener.listen(8)
        self.held = []

        def accept_and_ignore():
            while True:
                try:
                    conn, _ = self.listener.accept()
                except OSError:
                    return
                self.held.append(conn)
        threading.Thread(target=accept_and_ignore, daemon=True).start()
        self.addCleanup(self.listener.close)

    def test_the_caller_gives_up_and_falls_back(self):
        script = self.dir / "ok.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        with patch.object(hub_worker, "HANDSHAKE_TIMEOUT_SECONDS", 0.5):
            started = time.monotonic()
            with self.assertRaises(hub_worker.WorkerUnavailable):
                hub_worker.WorkerProcess("example", str(script), str(self.dir), {})
            self.assertLess(time.monotonic() - started, 3)

    def test_ping_gives_up(self):
        started = time.monotonic()
        self.assertIsNone(hub_worker.ping("example"))
        self.assertLess(time.monotonic() - started, hub_worker.CONNECT_TIMEOUT_SECONDS + 2)

    def test_the_broker_falls_back_to_a_subprocess(self):
        jems_root = self.dir / "jems"
        handler = jems_root / "tools" / "talk" / "request_handler.py"
        handler.parent.mkdir(parents=True)
        handler.write_text(
            "import json, os, sys\nrequest = json.load(sys.stdin)\n"
            "print(json.dumps({'protocol': 'jems.response.v1', 'request_id': request['request_id'],"
            " 'status': 'succeeded', 'result': {'worker': os.environ.get('JEMS_HUB_WORKER_CLIENT')}}))\n",
            encoding="utf-8")
        envelope = {"protocol": "jems.request.v1", "request_id": "r-1", "client": "example", "caller": "webapp",
                    "capability": "talk.say", "input": {}}
        with patch.object(hub_worker, "HANDSHAKE_TIMEOUT_SECONDS", 0.5):
            response = request_broker._run_target(jems_root, "talk", "main", envelope, dict(os.environ), 30)
        self.assertEqual(response["result"], {"worker": None})


class CompiledScriptTests(unittest.TestCase):

    def setUp(self):
        import runpy
        self.runpy = runpy
        # The cache hooks runpy's private _get_code_from_file, and installs
        # nothing on a Python without it (scripts are then compiled per run,
        # as before). Read it with getattr, and put back whatever was there.
        self.original = getattr(runpy, "_get_code_from_file", None)
        if self.original is None:
            self.skipTest("this Python's runpy has no _get_code_from_file; the worker runs without the cache")
        patcher = patch.object(runpy, "_get_code_from_file", self.original)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.dict(hub_worker._COMPILED, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "script.py"

    def run_path(self, source=None):
        if source is not None:
            self.path.write_text(source, encoding="utf-8")
        return self.runpy.run_path(str(self.path), run_name="__main__")

    def test_compiled_once_and_run_as_before(self):
        source = "import sys\nresult = (__name__, __file__, sys.argv[:0], [n * n for n in range(4)])\n"
        before = self.run_path(source)["result"]
        hub_worker._cache_compiled_scripts()
        hub_worker._cache_compiled_scripts()  # installed once
        compiled, real = [], compile
        with patch("builtins.compile", side_effect=lambda *a, **k: compiled.append(a[1]) or real(*a, **k)):
            first = self.run_path()["result"]
            second = self.run_path()["result"]
            preload = self.runpy.run_path(str(self.path), run_name="__jems_preload__")["result"]
        self.assertEqual(first, before)
        self.assertEqual(second, before)
        self.assertEqual(preload[1:], before[1:])
        self.assertEqual(compiled, [str(self.path)])

    def test_a_changed_script_is_compiled_again(self):
        hub_worker._cache_compiled_scripts()
        self.assertEqual(self.run_path("result = 1\n")["result"], 1)
        self.assertEqual(self.run_path("result = 22\n")["result"], 22)
        self.assertEqual(self.run_path("result = 3\n")["result"], 3)  # same size as the first
        self.path.unlink()
        with self.assertRaises(OSError):
            self.run_path()


class StdStreamTests(unittest.TestCase):
    """The request's stdin, stdout, and stderr work on pipes and sockets."""

    def check(self, read_fd, write_fd):
        writer = hub_worker._new_std(write_fd, "w", "utf-8")
        writer.write("héllo\nline two\n")
        writer.flush()
        os.close(write_fd)
        reader = hub_worker._new_std(read_fd, "r", "utf-8")
        self.assertEqual(reader.readline(), "héllo\n")
        self.assertEqual(reader.read(), "line two\n")
        os.close(read_fd)

    def test_pipes(self):
        read_fd, write_fd = os.pipe()
        self.check(read_fd, write_fd)

    @unittest.skipUnless(POSIX, "needs Unix sockets")
    def test_sockets(self):
        import socket
        left, right = socket.socketpair()
        read_fd, write_fd = left.detach(), right.detach()
        self.check(read_fd, write_fd)


class SwitchTests(unittest.TestCase):
    def test_off_unless_the_host_turns_it_on(self):
        self.assertFalse(hub_worker.enabled({}))
        self.assertFalse(hub_worker.enabled({"JEMS_HUB_WORKER": "off"}))
        self.assertEqual(hub_worker.enabled({"JEMS_HUB_WORKER": "on"}), POSIX)

    def test_client_names_are_checked(self):
        for bad in ("", "../x", "Example", "a/b", "x" * 65):
            self.assertFalse(hub_worker.valid_client(bad))
        self.assertTrue(hub_worker.valid_client("acme-north"))

    def test_each_clients_root_has_its_own_directory(self):
        one = hub_worker.run_dir({"JEMS_CLIENTS_ROOT": "/a"})
        two = hub_worker.run_dir({"JEMS_CLIENTS_ROOT": "/b"})
        self.assertNotEqual(one, two)


@unittest.skipUnless(POSIX, "needs fork and Unix sockets")
class RefusalTests(unittest.TestCase):
    """A socket folder open to other users: the worker still refuses, and now says why."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()
        self.run_dir.chmod(0o755)
        self.env = {"PATH": os.environ.get("PATH", ""), "JEMS_HUB_WORKER": "on",
                    "JEMS_HUB_WORKER_DIR": str(self.run_dir), "JEMS_CLIENTS_ROOT": self.tmp.name}

    def run_worker(self, action):
        return subprocess.run([sys.executable, str(WORKER), action, "--client", "example"], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_serve_says_why_it_refuses(self):
        done = self.run_worker("serve")
        self.assertEqual(done.returncode, 3)
        self.assertIn("jems hub worker for example not started", done.stderr)
        self.assertIn("open to other users (mode 755)", done.stderr)
        self.assertIn("JEMS_HUB_WORKER_DIR", done.stderr)
        self.assertFalse((self.run_dir / "example.sock").exists())

    def test_start_says_so_before_detaching(self):
        done = self.run_worker("start")
        self.assertEqual(done.returncode, 3)
        self.assertIn(str(self.run_dir), done.stderr)
        self.assertFalse((self.run_dir / "example.lock").exists())

    def test_a_private_folder_has_no_problem(self):
        self.run_dir.chmod(0o700)
        self.assertIsNone(hub_worker.unsafe_dir(self.run_dir))
        self.run_dir.chmod(0o750)
        self.assertIn("mode 750", hub_worker.unsafe_dir(self.run_dir) or "")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().split()[2] != "Z"
    except OSError:
        return True


if __name__ == "__main__":
    unittest.main()
