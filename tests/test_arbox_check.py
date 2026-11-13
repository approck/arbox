import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "src" / "arbox-check.py"
SPEC = importlib.util.spec_from_file_location("arbox_check", SCRIPT)
client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client)


class FakeStream:
    """Stands in for sys.stdout / sys.stderr, which the client writes as bytes."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def write(self, text):
        self.buffer.write(text.encode())

    def flush(self):
        pass


class RequestTests(unittest.TestCase):
    def request(self, *argv):
        return client.build_request(client.parse_args(list(argv)))

    def test_run_request_carries_only_what_was_given(self):
        self.assertEqual(
            self.request("run", "--scratch", "h1", "--", "cargo", "test", "--", "--nocapture"),
            {"op": "run", "argv": ["cargo", "test", "--", "--nocapture"], "scratch": "h1"},
        )
        self.assertEqual(
            self.request("run", "--scratch", "h1", "--env", "A=1=2", "--env", "B=",
                         "--memory-mb", "512", "--cpus", "0.5", "--timeout", "30", "--", "ls"),
            {"op": "run", "argv": ["ls"], "scratch": "h1", "env": {"A": "1=2", "B": ""},
             "memory_mb": 512, "cpus": 0.5, "timeout_secs": 30},
        )
        self.assertEqual(
            self.request("run", "--scratch", "b1", "--browser", "--", "playwright", "test"),
            {"op": "run", "argv": ["playwright", "test"], "scratch": "b1", "browser": True},
        )
        self.assertEqual(
            self.request("run", "--scratch", "w1", "--host", "app.test", "--host", "s3.test", "--", "ls"),
            {"op": "run", "argv": ["ls"], "scratch": "w1", "hosts": ["app.test", "s3.test"]},
        )
        # Without `--`, the first non-option word starts the command.
        self.assertEqual(self.request("run", "--scratch", "h1", "ls", "-la")["argv"], ["ls", "-la"])
        self.assertEqual(self.request("describe"), {"op": "describe"})

    def test_cwd_is_sent_absolute(self):
        with patch("os.getcwd", return_value="/work"):
            req = self.request("run", "--scratch", "h1", "--cwd", "sub", "--", "ls")
        self.assertEqual(req["cwd"], "/work/sub")

    def test_bad_input_is_refused(self):
        with self.assertRaises(ValueError):
            self.request("run", "--scratch", "h1", "--env", "NOVALUE", "--", "ls")
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            client.parse_args(["run", "--scratch", "h1", "--"])
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            client.parse_args(["run", "--", "ls"])

    def test_outcomes_map_to_fixed_exit_statuses(self):
        limits = {"memory_mb": 2048, "timeout_secs": 600}
        with patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(client.report({"exit_code": 3, "limits": limits}), 3)
            self.assertEqual(client.report({"exit_code": 137, "timed_out": True, "limits": limits}), 124)
            self.assertEqual(client.report({"exit_code": 137, "oom_killed": True, "limits": limits}), 137)
            self.assertEqual(client.report({"exit_code": None, "limits": limits}), 125)
        self.assertIn("timed out after 600s", err.getvalue())
        self.assertIn("out of memory (limit 2048 MiB)", err.getvalue())


class FrameTests(unittest.TestCase):
    def test_frames_round_trip_and_hangups_are_detected(self):
        a, b = socket.socketpair()
        with a, b:
            client.write_frame(a, client.STDOUT, b"hello")
            client.write_frame(a, client.STDIN_END)
            self.assertEqual(client.read_frame(b), (client.STDOUT, b"hello"))
            self.assertEqual(client.read_frame(b), (client.STDIN_END, b""))
            a.sendall(client.HEADER.pack(client.STDOUT, 10) + b"short")
            a.close()
            with self.assertRaises(client.Hangup):
                client.read_frame(b)

    def test_clean_end_of_stream_is_none(self):
        a, b = socket.socketpair()
        with b:
            a.close()
            self.assertIsNone(client.read_frame(b))


class EndToEndTests(unittest.TestCase):
    """The client against a fake runner on a real unix socket."""

    def setUp(self):
        (REPO / "TEMP").mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="arbox-check-", dir=REPO / "TEMP")
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "runner.sock")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.server.close)
        self.server.bind(self.path)
        self.server.listen(1)
        self.requests = []

    def serve(self, reply):
        def run():
            conn, _ = self.server.accept()
            with conn:
                kind, body = client.read_frame(conn)
                self.requests.append((kind, json.loads(body)))
                stdin = b""
                while json.loads(body)["op"] == "run":
                    kind, data = client.read_frame(conn)
                    if kind == client.STDIN_END:
                        break
                    stdin += data
                reply(conn, stdin)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def run_client(self, argv, stdin=b""):
        out, err = FakeStream(), FakeStream()
        r, w = os.pipe()
        os.write(w, stdin)
        os.close(w)
        with (
            open(r, "rb") as fake_stdin,
            patch.dict(os.environ, {client.SOCKET_ENV: self.path}),
            patch("sys.stdin", fake_stdin),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            code = client.main(argv)
        return code, out.buffer.getvalue(), err.buffer.getvalue()

    def test_streams_output_forwards_stdin_and_returns_the_exit_code(self):
        def reply(conn, stdin):
            client.write_frame(conn, client.STDOUT, b"got " + stdin)
            client.write_frame(conn, client.STDERR, b"warn\n")
            client.write_frame(conn, client.RESULT, json.dumps(
                {"exit_code": 3, "timed_out": False, "oom_killed": False, "limits": {}}).encode())
        thread = self.serve(reply)
        code, out, err = self.run_client(["run", "--scratch", "h1", "--", "cat"], stdin=b"input\n")
        thread.join(5)
        self.assertEqual(code, 3)
        self.assertEqual(out, b"got input\n")
        self.assertEqual(err, b"warn\n")
        self.assertEqual(self.requests, [
            (client.REQUEST, {"op": "run", "argv": ["cat"], "scratch": "h1"}),
        ])

    def test_runner_errors_are_reported(self):
        def reply(conn, _):
            client.write_frame(conn, client.ERROR, json.dumps({"error": "a scratch id is required"}).encode())
        thread = self.serve(reply)
        code, _, err = self.run_client(["run", "--scratch", "h1", "--", "ls"])
        thread.join(5)
        self.assertEqual(code, 125)
        self.assertIn(b"a scratch id is required", err)

    def test_a_hangup_is_a_runner_failure(self):
        thread = self.serve(lambda conn, _: None)
        code, _, err = self.run_client(["run", "--scratch", "h1", "--", "ls"])
        thread.join(5)
        self.assertEqual(code, 125)
        self.assertIn(b"closed the connection", err)

    def test_describe_prints_the_sandbox(self):
        description = {
            "workspace": "/w", "read_only": ["/r"], "scratch_root": "/s",
            "network": "none (own loopback only)",
            "defaults": {"memory_mb": 2048, "pids": 512, "cpus": 2.0, "timeout_secs": 600},
            "browser_defaults": {"memory_mb": 4096, "pids": 2048, "cpus": 2.0, "timeout_secs": 600},
            "browser_shm_size": "1g",
            "maxima": {"memory_mb": 8192, "pids": 4096, "cpus": 8.0, "timeout_secs": 3600},
            "parallel": 4, "fsize_bytes": 1 << 30, "tmp_size": "512m",
        }
        thread = self.serve(lambda conn, _: client.write_frame(
            conn, client.RESULT, json.dumps(description).encode()))
        code, out, _ = self.run_client(["describe"])
        thread.join(5)
        self.assertEqual(code, 0)
        self.assertIn(b"network:     none (own loopback only)", out)
        self.assertIn(b"memory 2048 MiB, 512 processes, 2 CPUs, 600s, 1024 MiB per file", out)
        self.assertIn(b"--browser:   memory 4096 MiB, 2048 processes, /dev/shm 1g", out)

    def test_without_a_runner_it_says_how_to_get_one(self):
        with patch.dict(os.environ, {}, clear=True), patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(client.main(["describe"]), 125)
        self.assertIn("--check-runner", err.getvalue())


class ProbeHelperTests(unittest.TestCase):
    def setUp(self):
        (REPO / "TEMP").mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="arbox-probe-", dir=REPO / "TEMP")
        self.addCleanup(directory.cleanup)
        self.root = directory.name

    def test_parsers(self):
        status = client.parse_status("Name:\tpython3\nCapEff:\t0000000000000000\nNoNewPrivs:\t1\n")
        self.assertEqual(status["CapEff"], "0000000000000000")
        self.assertEqual(status["NoNewPrivs"], "1")
        self.assertEqual(client.parse_size("512m"), 512 << 20)
        self.assertEqual(client.parse_size("1g"), 1 << 30)
        self.assertEqual(client.parse_size("4096"), 4096)
        self.assertEqual(client.parse_cpu_max("200000 100000"), 2.0)
        self.assertEqual(client.parse_cpu_max("150000 100000"), 1.5)
        self.assertIsNone(client.parse_cpu_max("max 100000"))

    def test_write_refusal_reports_the_errno_and_leaves_nothing_behind(self):
        self.assertIsNone(client.write_refusal(self.root))
        self.assertEqual(os.listdir(self.root), [])
        self.assertEqual(client.write_refusal(os.path.join(self.root, "missing")), "ENOENT")

    def test_find_sockets_respects_skip_and_depth(self):
        sub = os.path.join(self.root, "sub")
        os.mkdir(sub)
        path = os.path.join(sub, "s.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            self.assertEqual(client.find_sockets([self.root]), [path])
            self.assertEqual(client.find_sockets([self.root], skip={sub}), [])
            self.assertEqual(client.find_sockets([self.root], max_depth=0), [])
            self.assertEqual(client.find_sockets([os.path.join(self.root, "missing")]), [])

    def test_a_socket_in_a_read_only_mount_is_reported(self):
        tools = os.path.join(self.root, "tools")
        os.mkdir(tools)
        path = os.path.join(tools, "daemon.sock")
        expect = {
            "workspace": os.path.join(self.root, "workspace"),
            "scratch_root": os.path.join(self.root, "scratch"),
            "read_only": [tools],
        }
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            # The home walk is the host's own; this is about the mounts.
            with patch.object(client, "user_home", return_value=None):
                [(name, ok, detail)] = list(client.probe_sockets(expect))
        self.assertEqual(name, "sockets: none reachable")
        self.assertFalse(ok)
        self.assertIn(path, detail)

    def test_arbox_dir_may_hold_only_the_way_to_the_checks_root(self):
        home = os.path.join(self.root, "home")
        root = os.path.join(home, ".arbox", "checks", "42-0000beef")
        os.makedirs(os.path.join(root, "h1"))
        expect = {"scratch_root": root}

        def secrets():
            with patch.object(client, "user_home", return_value=home):
                [(_, ok, detail)] = list(client.probe_secrets(expect))
            return ok, detail

        # The scratch mount's own parents are not a leak.
        self.assertEqual(secrets(), (True, "none present"))
        # Anything else under ~/.arbox is: profiles hold credentials.
        os.makedirs(os.path.join(home, ".arbox", "profiles", "work"))
        self.assertEqual(secrets(), (False, ".arbox"))
        os.rmdir(os.path.join(home, ".arbox", "profiles", "work"))
        os.rmdir(os.path.join(home, ".arbox", "profiles"))
        # Another session's checks root beside this one counts too.
        os.makedirs(os.path.join(home, ".arbox", "checks", "43-0000cafe"))
        self.assertEqual(secrets(), (False, ".arbox"))
        os.rmdir(os.path.join(home, ".arbox", "checks", "43-0000cafe"))
        os.mkdir(os.path.join(home, ".ssh"))
        self.assertEqual(secrets(), (False, ".ssh"))

    def test_a_broken_probe_fails_without_hiding_the_rest(self):
        def broken(expect):
            yield "first", True, "fine"
            raise OSError("boom")

        def later(expect):
            yield "skipped one", None, "not on this host"
            yield "failed one", False, "detail"

        with patch.object(client, "PROBES", (broken, later)):
            results = client.probe({})
        self.assertEqual([(r["name"], r["status"]) for r in results], [
            ("first", "pass"), ("broken", "fail"), ("skipped one", "skip"), ("failed one", "fail"),
        ])
        self.assertIn("boom", results[1]["detail"])


DESCRIPTION = {
    "uid": 1000, "gid": 1000, "env_names": ["HOME", "PATH"],
    "workspace": "/w", "read_only": ["/r"], "scratch_root": "/s",
    "network": "none (own loopback only)",
    "defaults": {"memory_mb": 2048, "pids": 512, "cpus": 2.0, "timeout_secs": 600},
    "browser_defaults": {"memory_mb": 4096, "pids": 2048, "cpus": 2.0, "timeout_secs": 600},
    "browser_shm_size": "1g",
    "maxima": {"memory_mb": 8192, "pids": 4096, "cpus": 8.0, "timeout_secs": 3600},
    "parallel": 4, "fsize_bytes": 1 << 30, "tmp_size": "512m",
}


class VerifyTests(unittest.TestCase):
    """`verify` against a fake runner that answers every request it makes."""

    def setUp(self):
        (REPO / "TEMP").mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="arbox-verify-", dir=REPO / "TEMP")
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "runner.sock")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.server.close)
        self.server.bind(self.path)
        self.server.listen(8)
        self.requests = []
        self.timeout_reported = True
        self.resolved = b"127.0.0.1\n"
        thread = threading.Thread(target=self.serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        # Wakes the blocked accept() so the thread ends with the test; later
        # tests fork, and a lingering thread makes that unsafe.
        self.addCleanup(self.server.shutdown, socket.SHUT_RDWR)

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                _, body = client.read_frame(conn)
                request = json.loads(body)
                self.requests.append(request)
                while request["op"] == "run" and client.read_frame(conn)[0] != client.STDIN_END:
                    pass
                for kind, payload in self.answer(request):
                    client.write_frame(conn, kind, payload)

    def answer(self, request):
        def result(**fields):
            return client.RESULT, json.dumps({"exit_code": 0, "timed_out": False,
                                              "oom_killed": False, "limits": {}, **fields}).encode()
        if request["op"] == "describe":
            return [(client.RESULT, json.dumps(DESCRIPTION).encode())]
        argv = request["argv"]
        if argv[:2] == ["arbox-check", "probe"]:
            report = [
                {"name": "network: only the loopback interface", "status": "pass", "detail": "lo"},
                {"name": "limits: no swap", "status": "skip", "detail": "no cgroup v2 memory.swap.max"},
            ]
            return [(client.STDOUT, json.dumps(report).encode()), result()]
        if argv[0] == "sleep":
            return [result(exit_code=137, timed_out=self.timeout_reported)]
        if "memory_mb" in request:
            return [result(exit_code=137, oom_killed=True)]
        if "hosts" in request:
            return [(client.STDOUT, self.resolved), result()]
        return [(client.STDOUT, b"30\n"), result()]

    def verify(self, *argv):
        out = io.StringIO()
        with (
            patch.dict(os.environ, {client.SOCKET_ENV: self.path}),
            patch.object(client, "write_refusal", return_value="EROFS"),
            patch("sys.stdout", out),
        ):
            code = client.main(["verify", *argv])
        return code, out.getvalue()

    def test_all_controls_hold(self):
        code, out = self.verify()
        self.assertEqual(code, 0, out)
        for line in (
            "PASS  runner: answers on the session socket",
            "PASS  session: the checks root is read-only  (EROFS)",
            "PASS  network: only the loopback interface  (lo)",
            "SKIP  limits: no swap  (no cgroup v2 memory.swap.max)",
            "PASS  limits: a timeout kills the check",
            "PASS  limits: the memory cap kills the check",
            "PASS  limits: the process cap stops new processes  (30 of 200 threads started",
            "PASS  hosts: a requested name resolves to the check's loopback  (arbox-verify.test -> 127.0.0.1)",
            "arbox-check verify: 7 passed, 0 failed, 1 skipped",
        ):
            self.assertIn(line, out)
        named = [r for r in self.requests if "hosts" in r]
        self.assertEqual([r["hosts"] for r in named], [["arbox-verify.test"]])
        probe = json.loads(self.requests[1]["argv"][2])
        self.assertEqual(probe["scratch_id"], "arbox-verify")
        self.assertEqual(probe["tmp_bytes"], 512 << 20)
        self.assertEqual(probe["limits"], DESCRIPTION["defaults"])
        self.assertEqual(probe["env_names"], ["HOME", "PATH"])
        sleeps = [r for r in self.requests if r.get("argv", [None])[0] == "sleep"]
        self.assertEqual([r["timeout_secs"] for r in sleeps], [2])

    def test_a_limit_that_does_not_trip_fails_the_run(self):
        self.timeout_reported = False
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  limits: a timeout kills the check", out)
        self.assertIn("1 failed", out)

    def test_a_name_that_does_not_resolve_fails_the_run(self):
        self.resolved = b""
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  hosts: a requested name resolves to the check's loopback"
                      "  (arbox-verify.test -> no answer)", out)

    def test_browser_mode_probes_a_browser_check(self):
        code, out = self.verify("--browser")
        # The fake runner writes no screenshots, so that one check fails.
        self.assertEqual(code, 1)
        self.assertIn("FAIL  browser: Chromium and Firefox render a loopback page", out)
        browser = [r for r in self.requests if r.get("browser")]
        probe = json.loads(browser[0]["argv"][2])
        self.assertEqual(probe["shm_bytes"], 1 << 30)
        self.assertEqual(probe["limits"], DESCRIPTION["browser_defaults"])
        self.assertEqual(browser[1]["scratch"], "arbox-verify-browser")

    def test_an_unreachable_runner_is_125(self):
        with patch.dict(os.environ, {}, clear=True), patch("sys.stderr", io.StringIO()):
            self.assertEqual(client.main(["verify"]), 125)


if __name__ == "__main__":
    unittest.main()
