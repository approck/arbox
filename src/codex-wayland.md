# Codex clipboard wrapper

When host stdin and stdout are terminals, `arbox codex` invokes
`python3 /usr/local/libexec/arbox-codex.py` inside the container. Checking on
the host matters because Docker can allocate a TTY even with host stdout
piped. `src/dockerfile.rs` embeds the adjacent Python source alongside the
Dockerfile; both participate in the image hash and build context. The Dockerfile
copies the wrapper below the downloaded agents, so wrapper edits preserve those
cached layers.

Interactive Wayland launches use a private tmux server. Ctrl+V runs `wl-paste`:
text becomes a bracketed paste, while PNG/JPEG data is saved under
`~/.codex/arbox/clipboard/` and its path is pasted. Codex recognizes the image
path as an attachment. Files persist through the existing Codex state mount,
including `--profile` redirects; `--no-mount-codex` makes them ephemeral with
the rest of that session's state. `CODEX_HOME`, if set inside the container,
selects the state directory just as it does for Codex.

This bypasses arboard's requirement for Wayland data-control protocols, which
GNOME does not expose. It requires no extra host access or dependencies.
The tmux socket lives in the private `XDG_RUNTIME_DIR` tmpfs, not host state.
User tmux configuration is not loaded. Codex arguments pass through unchanged;
the approval-bypass flag continues to come from `launch::run_codex`.

Piped input/output, missing Wayland/runtime variables, help/version requests,
and known noninteractive Codex commands execute Codex directly. The command
check is deliberately conservative: any argument exactly matching a listed
command opts out, even if supplied as a prompt or an option's value. This
avoids parsing Codex's CLI while protecting command output and exit status.
`resume`, `fork`, and normal prompts use the wrapper on interactive Wayland
sessions. Keep the direct-command set current when Codex adds CLI commands.

Paste after Codex finishes initialization. Unsupported image MIME types and
clipboard failures produce a tmux status message; they do not submit a prompt.
The wrapper does not change Codex's `/copy` command or terminal-owned shortcuts.

Run `python3 -B -m unittest discover -s tests -p 'test_*.py'` for the wrapper's
unit tests. They use standard-library mocks and temporary directories under
the repository's `TEMP/`; no Docker, desktop clipboard, or Codex session is
needed.
