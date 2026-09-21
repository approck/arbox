# Codex clipboard wrapper

When host stdin and stdout are terminals, `arbox codex` invokes
`python3 /usr/local/libexec/arbox-codex.py` inside the container. Checking on
the host matters because Docker can allocate a TTY even with host stdout
piped. `src/dockerfile.rs` embeds the adjacent Python source alongside the
Dockerfile; both participate in the image hash and build context. The Dockerfile
copies the wrapper below the downloaded agents, so wrapper edits preserve those
cached layers.

Interactive Wayland launches run Codex on a pseudoterminal the wrapper owns and
copy bytes both ways, so terminal scrollback, mouse selection, and resizing
behave as they do without the wrapper. Ctrl+V is removed from the input stream
and runs `wl-paste` instead: text becomes a bracketed paste, while PNG/JPEG data
is saved under `~/.codex/arbox/clipboard/` and its path is pasted. Codex
recognizes the image path as an attachment. Ctrl+V is matched both as the
legacy control byte and as a kitty keyboard protocol sequence, because Codex
enables keyboard enhancement on terminals that support it; a sequence split
across reads is held briefly until it completes. Files persist through the
existing Codex state mount, including `--profile` redirects; `--no-mount-codex`
makes them ephemeral with the rest of that session's state. `CODEX_HOME`, if
set inside the container, selects the state directory just as it does for
Codex.

This bypasses arboard's requirement for Wayland data-control protocols, which
GNOME does not expose. It requires no extra host access or dependencies.
Codex arguments pass through unchanged; the approval-bypass flag continues to
come from `launch::run_codex`. Codex's exit status is returned, with a signal
death reported as 128 plus the signal number.

Piped input/output, missing Wayland/runtime variables, help/version requests,
and known noninteractive Codex commands execute Codex directly. The command
check is deliberately conservative: any argument exactly matching a listed
command opts out, even if supplied as a prompt or an option's value. This
avoids parsing Codex's CLI while protecting command output and exit status.
`resume`, `fork`, and normal prompts use the wrapper on interactive Wayland
sessions. Keep the direct-command set current when Codex adds CLI commands.

Paste after Codex finishes initialization. Unsupported image MIME types and
clipboard failures ring the bell and print a message on stderr; they do not
submit a prompt.
The wrapper does not change Codex's `/copy` command or terminal-owned shortcuts.

Run `python3 -B -m unittest discover -s tests -p 'test_*.py'` for the wrapper's
unit tests. They use standard-library mocks and temporary directories under
the repository's `TEMP/`; no Docker, desktop clipboard, or Codex session is
needed.
