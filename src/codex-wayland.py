#!/usr/bin/env python3
"""Run interactive Codex on Wayland with a Ctrl+V clipboard bridge."""

import fcntl
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import tty


# These commands must retain their normal stdout and exit status, even on a TTY.
# Matching whole arguments conservatively avoids parsing Codex's evolving CLI.
DIRECT_ARGS = {
    "--help", "-h", "--version", "-V", "help",
    "exec", "e", "review", "login", "logout", "mcp", "plugin",
    "app-server", "remote-control", "completion", "update", "doctor",
    "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
    "migrate-rollouts", "unarchive", "cloud", "exec-server", "features",
}

# Ctrl+V arrives as the legacy control byte, or as a kitty keyboard protocol
# sequence (codepoint 118, modifier 5 = ctrl + 1, optional event type) when
# Codex enables keyboard enhancement on a terminal that supports it.
CTRL_V = re.compile(rb"\x16|\x1b\[118(?::\d+)*;5(?::(?P<event>\d+))?u")
KEY_RELEASE = b"3"
# A read can split an escape sequence; this matches a trailing fragment that
# still lacks its final byte, so it is held until the rest arrives.
INCOMPLETE_ESCAPE = re.compile(rb"\x1b(?:\[[\d;:]{0,15})?\Z")
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
READ_SIZE = 65536


def read_clipboard(*args):
    return subprocess.run(
        ["wl-paste", *args], check=True, capture_output=True, timeout=10
    ).stdout


def write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def paste(sink):
    try:
        formats = read_clipboard("--list-types").decode().splitlines()
        image_format = next(
            (
                (mime, suffix)
                for mime, suffix in (("image/png", ".png"), ("image/jpeg", ".jpg"))
                if mime in formats
            ),
            None,
        )
        if image_format:
            mime, suffix = image_format
            payload = read_clipboard("--no-newline", "--type", mime)
            if not payload:
                raise ValueError("clipboard image is empty")
            state_dir = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            image_dir = state_dir / "arbox" / "clipboard"
            image_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The existing state mount keeps attachments readable after a rebuild or resume.
            with tempfile.NamedTemporaryFile(
                prefix="clipboard-", suffix=suffix, dir=image_dir, delete=False
            ) as image:
                image.write(payload)
                image_path = image.name
            payload = shlex.quote(image_path).encode()
        else:
            payload = read_clipboard("--no-newline", "--type", "text")
        # Codex recognizes an image path in a bracketed paste as an attachment.
        write_all(sink, PASTE_START + payload + PASTE_END)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.decode(errors="replace").strip()
        # The terminal is in raw mode, so the line needs an explicit carriage return.
        print(f"\a\r\nClipboard paste failed: {detail}\r", file=sys.stderr)
        return 1
    return 0


class InputFilter:
    """Strip Ctrl+V from terminal input and count the pastes it requests."""

    def __init__(self):
        self.pending = b""

    def feed(self, data, flush=False):
        buffer = self.pending + data
        forward = bytearray()
        pastes = 0
        position = 0
        for match in CTRL_V.finditer(buffer):
            forward += buffer[position:match.start()]
            position = match.end()
            if match.group("event") != KEY_RELEASE:
                pastes += 1
        tail = buffer[position:]
        fragment = None if flush else INCOMPLETE_ESCAPE.search(tail)
        cut = len(tail) if fragment is None else fragment.start()
        forward += tail[:cut]
        self.pending = tail[cut:]
        return bytes(forward), pastes


def copy_window_size(source, target):
    size = fcntl.ioctl(source, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
    fcntl.ioctl(target, termios.TIOCSWINSZ, size)


def proxy(master, stdin, stdout):
    """Copy bytes between the terminal and the child pty until the child exits."""
    input_filter = InputFilter()
    sources = [stdin, master]
    while True:
        timeout = 0.05 if input_filter.pending else None
        readable, _, _ = select.select(sources, [], [], timeout)
        if master in readable:
            try:
                data = os.read(master, READ_SIZE)
            except OSError:
                # Linux reports EIO on the master once the child closes its side.
                data = b""
            if not data:
                return
            write_all(stdout, data)
        if stdin in readable:
            data = os.read(stdin, READ_SIZE)
            if not data:
                sources.remove(stdin)
                continue
            forward, pastes = input_filter.feed(data)
        elif readable:
            continue
        else:
            forward, pastes = input_filter.feed(b"", flush=True)
        write_all(master, forward)
        for _ in range(pastes):
            paste(master)


def should_wrap(args):
    return bool(
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("WAYLAND_DISPLAY")
        and os.environ.get("XDG_RUNTIME_DIR")
        and not DIRECT_ARGS.intersection(args)
    )


def launch(args):
    if not should_wrap(args):
        os.execvp("codex", ["codex", *args])

    for command in ("wl-paste", "codex"):
        if shutil.which(command) is None:
            raise ValueError(f"required command is missing: {command}")

    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    master, slave = os.openpty()
    # Size the pty before exec so Codex never draws against the 0x0 default.
    copy_window_size(stdin, slave)
    child = os.fork()
    if child == 0:
        try:
            os.close(master)
            os.login_tty(slave)
            os.execvp("codex", ["codex", *args])
        except OSError as error:
            print(f"arbox: cannot start codex: {error}", file=sys.stderr)
        finally:
            os._exit(127)
    os.close(slave)

    # TIOCSWINSZ on the master makes the kernel deliver SIGWINCH to Codex.
    signal.signal(signal.SIGWINCH, lambda *_: copy_window_size(stdin, master))
    attributes = termios.tcgetattr(stdin)
    tty.setraw(stdin)
    try:
        proxy(master, stdin, stdout)
    finally:
        termios.tcsetattr(stdin, termios.TCSAFLUSH, attributes)
        os.close(master)
    _, status = os.waitpid(child, 0)
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    try:
        sys.exit(launch(sys.argv[1:]))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"arbox: Codex clipboard wrapper: {error}", file=sys.stderr)
        sys.exit(1)
