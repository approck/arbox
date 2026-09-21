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

    def test_images_persist_in_codex_state_and_are_pasted_as_quoted_paths(self):
        for mime, suffix in (("image/png", ".png"), ("image/jpeg", ".jpg")):
            with self.subTest(mime=mime):
                home = self.root / "home with spaces"
                content = b"opaque image bytes"
                with (
                    patch.dict(os.environ, {}, clear=True),
                    patch.object(Path, "home", return_value=home),
                    patch.object(wrapper, "read_clipboard", side_effect=[f"text/plain\n{mime}\n".encode(), content]) as reader,
                    patch.object(wrapper, "tmux") as tmux,
                ):
                    self.assertEqual(wrapper.paste("socket", "%3"), 0)
                reader.assert_any_call("--no-newline", "--type", mime)
                load, paste = tmux.call_args_list
                image_path = Path(shlex.split(load.kwargs["input"].decode())[0])
                self.assertEqual(image_path.parent, home / ".codex" / "arbox" / "clipboard")
                self.assertEqual(image_path.suffix, suffix)
                self.assertEqual(image_path.read_bytes(), content)
                if os.name != "nt":
                    self.assertEqual(image_path.stat().st_mode & 0o777, 0o600)
                buffer = load.args[3]
                self.assertEqual(load.args, ("socket", "load-buffer", "-b", buffer, "-"))
                self.assertEqual(paste.args, ("socket", "paste-buffer", "-d", "-p", "-b", buffer, "-t", "%3"))

    def test_text_is_pasted_without_shell_interpretation_or_newline_changes(self):
        text = b"line one\n'quoted' $(literal)\n"
        with (
            patch.object(wrapper, "read_clipboard", side_effect=[b"text/plain\n", text]) as reader,
            patch.object(wrapper, "tmux") as tmux,
        ):
            self.assertEqual(wrapper.paste("socket", "%4"), 0)
        reader.assert_called_with("--no-newline", "--type", "text")
        self.assertEqual(tmux.call_args_list[0].kwargs["input"], text)
        self.assertEqual(tmux.call_args_list[1].args[-2:], ("-t", "%4"))

    def test_clipboard_errors_report_failure_without_pasting(self):
        error = subprocess.CalledProcessError(1, ["wl-paste"], stderr=b"clipboard unavailable")
        for responses in ([error], [b"image/png\n", b""]):
            with self.subTest(responses=responses):
                with (
                    patch.object(wrapper, "read_clipboard", side_effect=responses),
                    patch.object(wrapper, "tmux") as tmux,
                    patch.object(sys, "stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(wrapper.paste("socket", "%0"), 1)
                self.assertEqual(tmux.call_count, 1)
                self.assertEqual(tmux.call_args.args[1], "display-message")
                self.assertIn("Clipboard paste failed:", stderr.getvalue())

    def test_interactive_launch_keeps_argv_and_uses_private_runtime_socket(self):
        args = ["--dangerously-bypass-approvals-and-sandbox", "resume", "--last", "a $(literal) prompt"]
        with (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root), "TMUX": "host-session"}, clear=True),
            patch.object(wrapper, "should_wrap", return_value=True),
            patch.object(shutil, "which", return_value="/usr/bin/tool"),
            patch.object(shutil, "get_terminal_size", return_value=os.terminal_size((120, 40))),
            patch.object(wrapper, "tmux") as tmux,
            patch.object(os, "execvpe") as attach,
        ):
            wrapper.launch(args)
        start, status, binding = tmux.call_args_list
        socket = start.args[0]
        self.assertEqual(socket.parent.parent, self.root)
        self.assertEqual(start.args[1:], (
            "-f", "/dev/null", "new-session", "-d", "-s", "codex",
            "-x", "120", "-y", "40", "-c", str(Path.cwd()), "codex", *args,
        ))
        self.assertNotIn("TMUX", start.kwargs["env"])
        self.assertEqual(status.args, (socket, "set-option", "-g", "status", "off"))
        self.assertEqual(binding.args[1:-1], ("bind-key", "-T", "root", "C-v", "run-shell", "-b"))
        self.assertEqual(shlex.split(binding.args[-1]), [sys.executable, str(SCRIPT), "--arbox-paste", str(socket), "#{pane_id}"])
        self.assertEqual(attach.call_args.args[:2], ("tmux", ["tmux", "-S", str(socket), "attach-session", "-t", "codex"]))


if __name__ == "__main__":
    unittest.main()
