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


if __name__ == "__main__":
    unittest.main()
