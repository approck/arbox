#!/usr/bin/env python3
"""Run interactive Codex on Wayland with a Ctrl+V clipboard bridge."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


# These commands must retain their normal stdout and exit status, even on a TTY.
# Matching whole arguments conservatively avoids parsing Codex's evolving CLI.
DIRECT_ARGS = {
    "--help", "-h", "--version", "-V", "help",
    "exec", "e", "review", "login", "logout", "mcp", "plugin",
    "app-server", "remote-control", "completion", "update", "doctor",
    "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
    "migrate-rollouts", "unarchive", "cloud", "exec-server", "features",
}


def tmux(socket, *args, **kwargs):
    return subprocess.run(
        ["tmux", "-S", str(socket), *args], check=True, timeout=10, **kwargs
    )


def read_clipboard(*args):
    return subprocess.run(
        ["wl-paste", *args], check=True, capture_output=True, timeout=10
    ).stdout


def paste(socket, pane):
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

        buffer = f"arbox-clipboard-{os.getpid()}"
        tmux(socket, "load-buffer", "-b", buffer, "-", input=payload)
        # Codex recognizes an image path in a bracketed paste as an attachment.
        tmux(socket, "paste-buffer", "-d", "-p", "-b", buffer, "-t", pane)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = error.stderr.decode(errors="replace").strip()
        tmux(
            socket, "display-message", "-d", "6000", "-t", pane,
            f"Clipboard paste failed: {detail}",
        )
        print(f"Clipboard paste failed: {detail}", file=sys.stderr)
        return 1
    return 0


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

    for command in ("tmux", "wl-paste", "codex"):
        if shutil.which(command) is None:
            raise ValueError(f"required command is missing: {command}")

    session_dir = Path(tempfile.mkdtemp(
        prefix="arbox-codex-", dir=os.environ["XDG_RUNTIME_DIR"]
    ))
    socket = session_dir / "tmux.sock"
    dimensions = shutil.get_terminal_size()
    environment = dict(os.environ)
    environment.pop("TMUX", None)
    tmux(
        socket,
        "-f", "/dev/null",
        "new-session", "-d", "-s", "codex",
        "-x", str(dimensions.columns), "-y", str(dimensions.lines),
        "-c", str(Path.cwd()),
        "codex", *args,
        env=environment,
    )
    tmux(socket, "set-option", "-g", "status", "off")
    helper = shlex.join([
        sys.executable, str(Path(__file__).resolve()),
        "--arbox-paste", str(socket), "#{pane_id}",
    ])
    tmux(socket, "bind-key", "-T", "root", "C-v", "run-shell", "-b", helper)
    os.execvpe(
        "tmux", ["tmux", "-S", str(socket), "attach-session", "-t", "codex"], environment
    )


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "--arbox-paste":
            sys.exit(paste(sys.argv[2], sys.argv[3]))
        launch(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"arbox: Codex clipboard wrapper: {error}", file=sys.stderr)
        sys.exit(1)
