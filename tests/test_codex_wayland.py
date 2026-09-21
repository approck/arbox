import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "src" / "codex-wayland.py"
SPEC = importlib.util.spec_from_file_location("codex_wayland", SCRIPT)
wrapper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wrapper)


class ClipboardWrapperTests(unittest.TestCase):
    def setUp(self):
        (REPO / "TEMP").mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="clipboard-test-", dir=REPO / "TEMP")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_wrap_selection_preserves_direct_commands_and_pipes(self):
        with (
            patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": str(self.root)}, clear=True),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
        ):
            for args in ([], ["resume", "--last"], ["fork", "--last"], ["explain this code"]):
                with self.subTest(args=args):
                    self.assertTrue(wrapper.should_wrap(args))
            for args in (["--help"], ["resume", "-h"], ["--version"], ["exec", "--json"], ["-c", "x=true", "doctor"]):
                with self.subTest(args=args):
                    self.assertFalse(wrapper.should_wrap(args))
            with patch.object(sys.stdin, "isatty", return_value=False):
                self.assertFalse(wrapper.should_wrap([]))
            with patch.object(sys.stdout, "isatty", return_value=False):
                self.assertFalse(wrapper.should_wrap([]))
            with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}):
                self.assertFalse(wrapper.should_wrap([]))

    def test_direct_exec_preserves_output_exit_code_and_literal_arguments(self):
        if os.name == "nt":
            self.skipTest("the wrapper runs in the Linux container")
        executable = self.root / "codex"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "print(json.dumps(sys.argv[1:]))\n"
            "sys.exit(17)\n"
        )
        executable.chmod(0o700)
        args = ["--dangerously-bypass-approvals-and-sandbox", "exec", "a 'quoted' $(literal) prompt"]
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env={**os.environ, "PATH": str(self.root) + os.pathsep + os.environ.get("PATH", "")},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 17)
        self.assertEqual(json.loads(result.stdout), args)
        self.assertEqual(result.stderr, "")

    def read_pasted(self, fd):
        data = os.read(fd, 65536)
        self.assertTrue(data.startswith(wrapper.PASTE_START))
        self.assertTrue(data.endswith(wrapper.PASTE_END))
        return data[len(wrapper.PASTE_START):-len(wrapper.PASTE_END)]

    def test_images_persist_in_codex_state_and_are_pasted_as_quoted_paths(self):
        for mime, suffix in (("image/png", ".png"), ("image/jpeg", ".jpg")):
            with self.subTest(mime=mime):
                home = self.root / "home with spaces"
                content = b"opaque image bytes"
                reader, sink = os.pipe()
                self.addCleanup(os.close, reader)
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch.object(Path, "home", return_value=home),
                    patch.object(wrapper, "read_clipboard", side_effect=[f"text/plain\n{mime}\n".encode(), content]) as clipboard,
                ):
                    self.assertEqual(wrapper.paste(sink), 0)
                os.close(sink)
                clipboard.assert_any_call("--no-newline", "--type", mime)
                image_path = Path(shlex.split(self.read_pasted(reader).decode())[0])
                self.assertEqual(image_path.parent, home / ".codex" / "arbox" / "clipboard")
                self.assertEqual(image_path.suffix, suffix)
                self.assertEqual(image_path.read_bytes(), content)
                if os.name != "nt":
                    self.assertEqual(image_path.stat().st_mode & 0o777, 0o600)

    def test_text_is_pasted_without_shell_interpretation_or_newline_changes(self):
        text = b"line one\n'quoted' $(literal)\n"
        reader, sink = os.pipe()
        self.addCleanup(os.close, reader)
        with patch.object(wrapper, "read_clipboard", side_effect=[b"text/plain\n", text]) as clipboard:
            self.assertEqual(wrapper.paste(sink), 0)
        os.close(sink)
        clipboard.assert_called_with("--no-newline", "--type", "text")
        self.assertEqual(self.read_pasted(reader), text)

    def test_clipboard_errors_report_failure_without_pasting(self):
        error = subprocess.CalledProcessError(1, ["wl-paste"], stderr=b"clipboard unavailable")
        for responses in ([error], [b"image/png\n", b""]):
            with self.subTest(responses=responses):
                reader, sink = os.pipe()
                self.addCleanup(os.close, reader)
                with (
                    patch.object(wrapper, "read_clipboard", side_effect=responses),
                    patch.object(sys, "stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(wrapper.paste(sink), 1)
                os.close(sink)
                self.assertEqual(os.read(reader, 1), b"")
                self.assertIn("Clipboard paste failed:", stderr.getvalue())

    def test_input_filter_strips_ctrl_v_in_both_encodings_and_keeps_the_rest(self):
        cases = (
            (b"abc\x16def", b"abcdef", 1),
            (b"\x1b[118;5u", b"", 1),
            (b"\x1b[118:86;5:1u", b"", 1),
            (b"\x1b[118;5:3u", b"", 0),
            (b"\x1b[118;6u\x1b[Ax", b"\x1b[118;6u\x1b[Ax", 0),
            (b"\x16\x16", b"", 2),
        )
        for data, forward, pastes in cases:
            with self.subTest(data=data):
                self.assertEqual(wrapper.InputFilter().feed(data), (forward, pastes))

    def test_input_filter_holds_split_escape_sequences_until_complete_or_flushed(self):
        input_filter = wrapper.InputFilter()
        self.assertEqual(input_filter.feed(b"ab\x1b[11"), (b"ab", 0))
        self.assertEqual(input_filter.feed(b"8;5ucd"), (b"cd", 1))
        self.assertEqual(input_filter.feed(b"\x1b"), (b"", 0))
        self.assertEqual(input_filter.feed(b"", flush=True), (b"\x1b", 0))
        self.assertEqual(input_filter.feed(b"\x1b[A"), (b"\x1b[A", 0))

    def test_proxy_passes_terminal_bytes_through_and_injects_pastes(self):
        if os.name == "nt":
            self.skipTest("the wrapper runs in the Linux container")
        import pty
        master, slave = os.openpty()
        terminal_in_read, terminal_in = os.pipe()
        terminal_out_read, terminal_out = os.pipe()
        for fd in (master, terminal_in_read, terminal_out_read):
            self.addCleanup(os.close, fd)
        child = os.fork()
        if child == 0:
            os.close(master)
            os.login_tty(slave)
            import tty as child_tty
            child_tty.setraw(0)
            os.write(1, b"ready")
            received = b""
            while not received.endswith(b"\x1b[201~"):
                received += os.read(0, 4096)
            os.write(1, received)
            os._exit(0)
        os.close(slave)
        self.assertEqual(os.read(master, 5), b"ready")
        os.write(terminal_in, b"hello \x16")
        os.close(terminal_in)
        with patch.object(wrapper, "read_clipboard", side_effect=[b"text/plain\n", b"pasted"]):
            wrapper.proxy(master, terminal_in_read, terminal_out)
        os.waitpid(child, 0)
        os.close(terminal_out)
        output = b""
        while chunk := os.read(terminal_out_read, 4096):
            output += chunk
        self.assertEqual(output, b"hello \x1b[200~pasted\x1b[201~")

    def test_interactive_launch_checks_tools_and_starts_codex_on_a_pty(self):
        args = ["--dangerously-bypass-approvals-and-sandbox", "resume", "--last", "a $(literal) prompt"]
        with (
            patch.object(wrapper, "should_wrap", return_value=True),
            patch.object(shutil, "which", return_value=None),
        ):
            with self.assertRaises(ValueError):
                wrapper.launch(args)
        with (
            patch.object(wrapper, "should_wrap", return_value=True),
            patch.object(shutil, "which", return_value="/usr/bin/tool"),
            patch.object(os, "openpty", return_value=(10, 11)),
            patch.object(wrapper, "copy_window_size"),
            patch.object(os, "fork", return_value=0),
            patch.object(os, "close"),
            patch.object(os, "login_tty") as login,
            patch.object(os, "execvp") as execvp,
            patch.object(os, "_exit", side_effect=SystemExit) as exit_,
        ):
            with self.assertRaises(SystemExit):
                wrapper.launch(args)
        login.assert_called_once_with(11)
        execvp.assert_called_once_with("codex", ["codex", *args])
        exit_.assert_called_once_with(127)


if __name__ == "__main__":
    unittest.main()
