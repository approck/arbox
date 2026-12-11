# arbox

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

# Linux, macOS, and Windows. Requires Docker.

## LLM Produced Code Notice

This was produced by LLM coding assistance under the direction of humans.
It may be rife with errors, omissions, and bad design decisions.
Use with caution and review the code before trusting it.

## Why?

Rust development is unique in that it has excellent cross-platform tooling
and does not need containerization for sane development. It would be a shame
to move to a full containerized development workflow just for sandbox
support.

The goal of this project is to make it easy to build a host-shaped Docker
container with the same uid, gid, Ubuntu codename, Rust toolchain, and
coding-agent setup (via mounts), and then make it equally easy to launch an
agent (claude, codex, opencode, agy, grok) inside that container with the
current git repo mounted at the same absolute path.

## About (LLM Generated)

A Docker-based agent sandbox for running Claude Code, Codex CLI, OpenCode,
Antigravity, Grok Build, and arbitrary build commands with a narrower view
of the host than a normal shell.

`arbox` builds a per-host Ubuntu image from an embedded Dockerfile, mirrors
your host uid/gid, bind-mounts the current git workspace at the same path,
and runs the requested command as you. The point is fast re-entry into a
host-shaped environment where edits still appear in your normal editor, but
the agent sees only the explicit mounts.

This is intentionally closer to a skinny chroot than to a hardened VM. It is
useful against accidents, prompt injection, and many dependency-script
mistakes; it is not a defense against Docker/container escape vulnerabilities
or a process that you intentionally gave access to your mounted credentials.

## Security model

- **The current git workspace is mounted read-write** at the same absolute
  path inside the container. Edits made by the agent are real host edits.
- **Git worktree common dirs are mounted read-write** when they live outside
  the workspace, so normal git operations keep working in worktrees.
- **Host `~/.rustup` is mounted read-only**, so rustup toolchain payloads
  are not writable from inside the container.
- **Host `~/.cargo` is mounted read-write.** This keeps cargo registry cache,
  config, and installed command shims shared with the host, but it also means
  a compromised process can modify files under `~/.cargo`, including
  `~/.cargo/bin`. Treat this as a convenience tradeoff, not a hard boundary.
- **Host `~/.gitconfig` is mounted read-only** when present, so git inside
  the container picks up your identity, aliases, and signing config.
- **`~/.local/bin` and `~/.local/share/claude` are deliberately NOT mounted.**
  Those hold the host's own agent binaries and claude version store; arbox
  runs the claude/codex/opencode/agy/grok versions baked into the image
  (bumped with `arbox update`), so mounting the host copies would only let
  them shadow the baked binaries on `PATH`. Only agent *state* is shared —
  see the next bullet.
- **Each agent verb mounts only its OWN data dir, read-write**, so config,
  credentials, history, memories, and sessions persist across container
  rebuilds without any agent seeing another's: `arbox claude` mounts
  `~/.claude` + `~/.claude.json` and nothing else, `arbox codex` mounts
  `~/.codex`, `arbox opencode` mounts `~/.config/opencode` +
  `~/.local/share/opencode`, `arbox agy` mounts `~/.gemini` +
  `~/.config/antigravity`, and `arbox grok` mounts `~/.grok`. `arbox
  graphify` mounts Claude's, since graphify drives claude. `arbox bash`,
  `arbox run`, `arbox playwright`, and `arbox deno` mount **none** of them. Override in
  either direction on any verb with `--mount-<agent>` / `--no-mount-<agent>`
  (see [State mounts](#state-mounts)). A compromised agent could
  modify whatever it is given. Note that
  opencode's data dir is not purely inert state: opencode downloads helper
  executables (LSP servers, ripgrep, fzf) into `~/.local/share/opencode/bin`,
  so this mount carries executables in both directions — a compromised
  container agent could tamper with binaries the host's own opencode later
  runs.
- **The host Wayland display socket is mounted by default** when the host
  has a Wayland session — enough for anything inside to open windows on your
  desktop and to read the clipboard (used by Claude's image paste and the
  Codex Ctrl+V wrapper). `--no-mount-wayland` withholds it. Only the socket file is mounted,
  not the full `$XDG_RUNTIME_DIR`, and the X11 socket is never mounted: X11
  has no client isolation, whereas a Wayland client sees only its own
  windows, which is what makes a default-on display tolerable. See
  [Wayland windows](#wayland-windows---mount-wayland).
- **The GPU is NOT bound unless you pass `--gpu`.** With the flag, the DRM
  render nodes under `/dev/dri` (`renderD*`, never `card*`) are passed
  through with `--device` and the owning group (`render`) is added inside
  the container — which grants access even if your host user isn't in that
  group. On a host with NVIDIA's driver and the NVIDIA Container Toolkit,
  the flag instead passes `--gpus all`, which mounts the driver's libraries
  from the host and the whole `/dev/nvidia*` set; with the driver but no
  toolkit it refuses to launch and prints the install steps. Windows do not
  need any of it: the image's Mesa renders in software. It stays opt-in
  because a render node exposes the DRM driver's ioctl surface (a kernel
  escape route if the driver has a bug) and GPU memory that other processes'
  data can leak through. See [GPU](#gpu---gpu).
- **Audio is NOT bound unless you pass `--audio` or `--voice`.** With either
  flag, the container gets the host's PulseAudio/PipeWire socket and/or the
  ALSA devices under `/dev/snd` — that is a live microphone and speakers for
  whatever runs inside, so it stays opt-in and per-invocation. `--voice` is
  `--audio` plus the agent's voice-mode switch. Passing
  `/dev/snd` also adds the device nodes' owning group (usually `audio`) as a
  supplementary group inside the container, which grants that access even if
  your host user isn't in that group. See
  [Audio](#audio---audio---voice).
- **Your Cloudflare login reaches the container only under `arbox wrangler`.**
  That verb runs the image's wrangler against your account, so it mounts
  wrangler's global config dir read-write; every other verb leaves it out of
  the mount list entirely, and holds no Cloudflare credential at all. The token
  cached there is refreshable and account-wide — it can deploy, read your
  zones, and write secrets — so `arbox claude` deliberately doesn't get it.
  `--mount-wrangler` / `--no-mount-wrangler` override either way. Note that the
  local development loop needs no credential regardless: `wrangler dev`
  simulates KV, R2, D1, Durable Objects and Queues on the machine. See
  [Cloudflare / wrangler](#cloudflare--wrangler).
- **Your GitHub login reaches the container only under `arbox gh`.** That
  verb runs the image's `gh` against your account, so it mounts gh's config
  dir read-write; every other verb leaves it out. The token `gh auth login`
  stores there can read and push every repo the account can reach, so `arbox
  claude` deliberately doesn't get it. `--mount-gh` / `--no-mount-gh`
  override either way. See [GitHub / gh](#github--gh).
- **USB serial devices are NOT bound unless you pass `--serial`.** With the
  flag, every `/dev/ttyUSB*` and `/dev/ttyACM*` node on the host (or just the
  ones named with `--serial-dev`) is passed through with `--device`, the
  owning group (usually `dialout`) is added inside the container, and the
  host's udev database under `/run/udev` is mounted read-only so port
  enumeration can identify boards. That is a live link to whatever hardware
  is plugged in — flashing a bricked firmware is a real outcome — so it stays
  opt-in and per-invocation. See [USB serial](#usb-serial---serial).
- **Your ssh-agent is NOT reachable unless you pass `--ssh-agent`.** With the
  flag, the agent socket named by `$SSH_AUTH_SOCK` is bind-mounted, plus
  `~/.ssh/known_hosts` and `~/.ssh/config`, both read-only — never the rest
  of `~/.ssh` — so the private keys never enter the container, but anything
  inside can have the agent sign with them — push to every SSH remote they
  unlock — until the container exits. The agent protocol has no read-only
  mode: a client can also add keys or remove every key the agent holds. See
  [SSH agent](#ssh-agent---ssh-agent).
- **Target code runs in throwaway check containers only with
  `--check-runner`.** With the flag, the host `arbox` process serves a socket
  that is mounted into the container, plus a read-only view of the checks'
  scratch dirs. Through it, `arbox-check run` starts a sibling container from a
  fixed template: no network, the workspace and toolchain read-only, one
  writable scratch dir, all capabilities dropped, and memory, CPU, process,
  and time limits. Nothing else is mounted in a check: no credentials, agent
  state, or sockets. The socket is still a path from the container to a host
  process that starts containers, so it stays opt-in and per-invocation.
  `--check-ro PATH` adds a host directory of your choosing, read-only, to
  every check; target code can read all of it. See
  [Sandboxed checks](#sandboxed-checks---check-runner).
- **Host UID/GID are mirrored** so files written from the container are owned
  by you on the host.
- **The container uses host networking** (`--network host`) because coding
  agents and package managers often need normal network behavior. Do not
  treat the network as isolated. This is passed unconditionally on every
  platform, but only does what it says on Linux: on Windows and macOS,
  Docker Desktop's host-networking mode is off by default, so `--network
  host` is silently a no-op there and `localhost` inside the container
  resolves to the Docker Desktop VM, not your machine — see the `opencode`
  row above for the concrete symptom.
- **`/dev/shm` is bumped to 1 GB.** Docker's 64 MB default crashes Chromium
  on non-trivial pages; the bump removes the need for
  `--disable-dev-shm-usage` on every Playwright launch.
- **Inside the container, agents run with `--dangerously-skip-permissions` /
  `--dangerously-bypass-approvals-and-sandbox`.** This is intentional: the
  Docker boundary and explicit mount list are the sandbox.

The host kernel still trusts Docker and the container runtime. This project
defends against common development-agent accidents and many malicious
project-level scripts, not against a determined attacker with a container
escape or host shell access.

## Requirements

- **Ubuntu Linux, macOS, or Windows** host with Docker. On Linux, the image is
  built from your host's Ubuntu codename so libc and toolchain behavior line
  up with the host. On macOS and Windows, the image runs `ubuntu:noble`
  inside Docker Desktop.
- **Docker Engine** on `PATH`. On macOS and Windows, Docker Desktop is
  required.
- **[rustup](https://rustup.rs)** installed on the host (Linux only). `~/.cargo`
  and `~/.rustup` must exist before launching arbox. On macOS and Windows,
  rustup is installed inside the container automatically instead — a macOS
  host's own rustup toolchain can't run inside the Linux container, so it
  isn't mounted. This also means the cargo registry/build cache is baked
  into the image rather than shared with the host: on Linux it persists in
  `~/.cargo` across every `arbox` invocation, but on macOS and Windows each
  `docker run --rm` container starts from the same baked image state, so
  `cargo build`'s downloads are re-fetched every session.
- **Git** on the host. The workspace is resolved via `git rev-parse
  --show-toplevel`.
- **For the AI agents (claude, codex, opencode, agy, grok): nothing on the
  host.** All five CLIs are baked into the image. The first time you run a
  given verb, arbox creates the agent's state paths on the host (`~/.claude`
  + `~/.claude.json` for claude, `~/.codex` for codex, `~/.config/opencode` +
  `~/.local/share/opencode` for opencode, `~/.gemini` +
  `~/.config/antigravity` for agy, `~/.grok` for grok) and bind-mounts them
  in so credentials and history persist across subsequent runs.

## Install

From source:

```bash
git clone https://github.com/approck/arbox
cd arbox
cargo install --path .
```

This drops `arbox` into `~/.cargo/bin`. Make sure that's on your `PATH`.

## Quick start

```bash
cd ~/code/some-rust-project
arbox status                       # inspect detected host facts and mounts
arbox update                       # refresh agents to latest; auto-builds if missing
arbox bash                         # interactive bash, project auto-mounted
arbox run cargo test               # one-off command
arbox claude                       # Claude Code, project auto-mounted
arbox codex                        # Codex CLI, project auto-mounted
arbox opencode                     # OpenCode TUI (local Ollama works on Linux)
arbox agy                          # Google Antigravity CLI
arbox grok                         # xAI Grok Build CLI
```

The first build can take a few minutes because the image installs common
development packages plus uv, deno, Node 26, bun, pnpm, wrangler, gh, graphify, Playwright
with chromium + firefox baked in (~700 MB just for the browsers), and all five
coding agents (claude, codex, opencode, agy, grok). Subsequent launches reuse the per-host
image tag, which is `arbox:<ubuntu-codename>-uid<uid>-<dockerfile-hash>`.
The build-content hash is the trailing 8 hex chars; editing the embedded
Dockerfile, Codex clipboard wrapper, or `arbox-check` client changes the hash, which makes the next launch verb
notice the missing tag and rebuild automatically. `arbox clean` wipes every
image with your host's prefix, including stale ones from earlier Dockerfile
revisions.

The Dockerfile is multi-arch via BuildKit's `TARGETARCH`. amd64 (x86_64) and
arm64 (aarch64) hosts both work; other architectures fail the build with a
clear message.

## Commands

| Command                         | Description |
|---------------------------------|-------------|
| `arbox [OPTIONS] claude ARGS...` | Run Claude Code with `--dangerously-skip-permissions`. Binary baked into image; `~/.claude` + `~/.claude.json` mount from the host, and no other agent's state does. With `--voice`, starts with voice mode already enabled. |
| `arbox [OPTIONS] codex ARGS...` | Run Codex CLI with `--dangerously-bypass-approvals-and-sandbox`. Interactive Wayland sessions use a pseudoterminal wrapper for Ctrl+V text and image paste. Binary baked into image; `~/.codex` mounts from the host, and no other agent's state does. |
| `arbox [OPTIONS] opencode ARGS...` | Run the OpenCode TUI. Binary baked into image; `~/.config/opencode` (config) and `~/.local/share/opencode` (auth in `auth.json`, sessions) mount from the host, and no other agent's state does. Host-local providers like Ollama on `localhost:11434` work via host networking on Linux; on Windows and macOS, Docker Desktop reaches them only with its opt-in host-networking feature enabled. |
| `arbox [OPTIONS] agy ARGS...`   | Run Google Antigravity's `agy` CLI. Binary baked into image; `~/.gemini` and `~/.config/antigravity` mount from the host, and no other agent's state does. First-time auth uses agy's SSH-style URL+code flow since libsecret isn't reachable inside the container. |
| `arbox [OPTIONS] grok ARGS...`  | Run xAI's Grok Build CLI. Binary baked into image; `~/.grok` mounts from the host (token lives in `~/.grok/auth.json`), and no other agent's state does. |
| `arbox [OPTIONS] bash ARGS...`  | Open an interactive login bash inside the container (args go to `bash -l`, so `arbox bash -c 'cargo test'` works). No agent state is mounted — add `--mount-<agent>` before the verb to run one from the shell. |
| `arbox [OPTIONS] playwright ARGS...` | Run the Playwright CLI (`test`, `codegen`, `show-report`, …). Image ships Node + Playwright + chromium + firefox. No agent state is mounted. |
| `arbox [OPTIONS] deno ARGS...` | Run deno (`task`, `run`, `test`, …) from the image. No agent or tool state is mounted — add `--mount-wrangler` / `--mount-gh` before the verb when a task needs that login. |
| `arbox [OPTIONS] graphify ARGS...` | Run graphify (`install`, `update .`, `query`, …) from the image, writing `graphify-out/` in the workspace. Mounts `~/.claude` + `~/.claude.json`, and no other agent's state, because graphify drives claude. See [graphify](#graphify). |
| `arbox [OPTIONS] wrangler ARGS...` | Run the Cloudflare Workers CLI (`dev`, `deploy`, `d1`, …) from the image, so the host needs neither node nor wrangler. The only verb that mounts wrangler's config dir, so your `wrangler login` carries over. |
| `arbox [OPTIONS] gh ARGS...`    | Run the GitHub CLI (`pr`, `issue`, `run`, `auth`, …) from the image. The only verb that mounts gh's config dir, so your `gh auth login` carries over and `git push` over HTTPS works via `gh auth git-credential`. |
| `arbox [OPTIONS] run CMD...`    | Run a one-off command inside the container. No agent state is mounted. |
| `arbox update`                  | Refresh the baked-in agents (claude, codex, opencode, agy, grok) to their latest published versions, rebuilding only the agent layers (quick — the apt/node/playwright layers stay cached). Builds the image from scratch if it doesn't exist yet. |
| `arbox update --force`          | Full clean rebuild of the entire image (`--no-cache`): re-runs apt, node, the Playwright browser downloads, everything. |
| `arbox install-nvidia-container-toolkit` | Install the NVIDIA Container Toolkit on an Ubuntu host (apt via sudo, every step printed first), the piece `--gpu` needs for an NVIDIA GPU. Also choice (2) of the menu `--gpu` shows when it is missing. See [NVIDIA](#nvidia). |
| `arbox status`                  | Show host facts, mount layout, image presence, network mode, whether the wrangler and gh config dirs are bound, detected host audio, USB serial devices, Wayland socket, and GPU nodes, and the check runner. Works outside a git repository (skips the workspace mount in that case). |
| `arbox clean`                   | Remove every arbox image whose tag has the current host's prefix, after removing check containers and `~/.arbox/run` / `~/.arbox/checks` dirs left by `--check-runner` sessions that are no longer running. |

**arbox options go before the verb. Everything after the verb belongs to the
verb**, verbatim — arbox parses none of it, not even `--help`:

```bash
arbox --voice --mount-gh claude --resume     # --voice/--mount-gh are arbox's; --resume is claude's
arbox claude --help                          # claude's help, not arbox's
arbox gh pr create --fill                    # gh sees: pr create --fill
arbox --rw ~/scratch run -- cargo test       # the `--` of older docs is still accepted
```

The flip side: an arbox option written after the verb is handed to the tool
(`arbox claude --voice` starts claude with a `--voice` argument it doesn't
know). arbox spots that and prints a warning on stderr before launching —
`arbox: warning: `--voice` comes after `claude`, so it is passed to claude…` —
so the tool's own "unknown option" error has an explanation next to it. It is
only a warning: codex and wrangler have a `--profile` of their own, and `run`
can wrap anything. `arbox --help` lists every option.

`claude`, `codex`, `opencode`, `agy`, `grok`, `playwright`, `deno`, `graphify`,
`wrangler`, `gh`, `bash`, and `run` must be invoked from inside a git repository — they mount the git toplevel as
the workspace and `cd` into your current directory. `status`, `update`,
`clean`, and `install-nvidia-container-toolkit` do not require a repo.

### Extra bind-mount flags

Every launch verb accepts zero or more `--rw <PATH>` and `--ro <PATH>`
options ahead of it. Each path is canonicalized (relative paths and symlinks
resolve against the host filesystem) and mounted at the same absolute path
inside the container.

```bash
arbox --rw ~/scratch bash
arbox --rw /tmp/build-out --ro /opt/data run cargo build
arbox --rw ~/code/sibling-repo --ro ~/datasets/fixtures claude
```

Required to exist on the host; launches fail loudly if a path is missing.

### State mounts

Each tool's credentials and history live in a dot-directory on your host, and
**a launch mounts only the ones its verb needs**:

| Verb | State mounted |
|------|---------------|
| `arbox claude`     | `~/.claude`, `~/.claude.json` |
| `arbox codex`      | `~/.codex` |
| `arbox opencode`   | `~/.config/opencode`, `~/.local/share/opencode` |
| `arbox agy`        | `~/.gemini`, `~/.config/antigravity` |
| `arbox grok`       | `~/.grok` |
| `arbox wrangler`   | wrangler's config dir (`~/.config/.wrangler` on Linux) |
| `arbox gh`         | gh's config dir (`~/.config/gh`) |
| `arbox graphify`   | `~/.claude`, `~/.claude.json` |
| `arbox bash`, `arbox run`, `arbox playwright`, `arbox deno` | none |

So `arbox codex` cannot read your Claude credentials, plans, or session
history; `arbox claude` holds no Cloudflare or GitHub token; and `arbox
playwright test` holds nothing at all. This is the default; nothing is needed
to get it.

Two options override it in either direction, on any verb:

```bash
arbox --mount-claude bash                  # shell that can run claude
arbox --mount-claude --mount-codex bash    # …or either of two
arbox --no-mount-claude claude             # claude with throwaway state
arbox --mount-grok run grok "summarize this diff"
arbox --mount-wrangler bash                # shell that can deploy
arbox --no-mount-wrangler wrangler dev     # local dev, no credential in the box
arbox --mount-wrangler deno task deploy    # deno task that shells out to wrangler
arbox --mount-gh claude                    # claude that can open PRs and push
```

`--mount-<name>` adds that state whatever the verb's default;
`--no-mount-<name>` removes it, including on the tool's own verb. Both exist
for all seven: `claude`, `codex`, `opencode`, `agy`, `grok`, `wrangler`, `gh`.

The consequence worth knowing: launching an agent from `arbox bash` without the
matching flag gives you an *unauthenticated* agent that writes throwaway state
inside the container and loses it on exit. That is intended — the sandbox shell
is not a blanket grant of every credential you own — but it means the
agent-from-a-shell workflow needs `--mount-<agent>` spelled out. Running the
agent verb directly (`arbox claude`) needs nothing.

`arbox status` lists **every** agent's state paths — the full map of what some
verb could mount, so `arbox --profile NAME status` still shows you where a
profile redirects — and spells out that any one launch mounts a subset.
`--no-mount-<name>` subtracts from that list, `--mount-wrangler` /
`--mount-gh` add the tool config dirs:

```
$ arbox status
mounts (host -> container path):
  /home/jason/code/appcove/arbox (rw)
  /home/jason/.cargo (rw)
  ...
state mounts:
  each agent verb mounts only its own state (claude, codex, opencode, agy, grok);
  `arbox wrangler` mounts wrangler's config dir (your Cloudflare login);
  `arbox gh` mounts gh's config dir (your GitHub login);
  `arbox graphify` mounts claude's state (graphify drives claude);
  bash, run, playwright and deno mount none of it.
  override on any verb with --mount-<name> / --no-mount-<name>.
  wrangler config: /home/jason/.config/.wrangler (bound only with `arbox wrangler` or --mount-wrangler)
  gh config: /home/jason/.config/gh (bound only with `arbox gh` or --mount-gh)
  (the mounts above list every agent's state — one launch mounts a subset.)
```

### Audio (`--audio`, `--voice`)

No sound reaches the container by default. Two flags (before any launch verb)
bind the host's audio hardware in:

- `--audio` binds the speakers and microphone and nothing else. Use it to
  develop or test an app that plays or records sound, or for media tests.
- `--voice` is `--audio` plus the agent's voice mode. On `arbox claude` it
  also switches Claude Code's voice mode on for that session; on every other
  verb it is the same as `--audio`.

```bash
arbox --audio run cargo run           # a cpal/rodio/Bevy app plays on the host speakers
arbox --audio bash                    # then: rec /tmp/t.wav trim 0 3 && play /tmp/t.wav
arbox --audio run pactl info
arbox --voice claude                  # voice mode already on; hold space to talk
```

Claude Code has no voice CLI flag — voice is a setting (`voice.enabled`) that
`/voice` writes into `~/.claude/settings.json`, and that file is mounted from
the host, so toggling it inside the box would flip voice on for your host's
claude too. `--voice` instead passes `--settings '{"voice":{"enabled":true}}'`,
which layers onto the effective settings for that run only and leaves your
`voice.mode` (hold vs tap) preference alone. That is the whole difference
between the two flags; the audio binding below is identical.

arbox binds whichever of these the host actually has:

| Host thing                                          | How it's passed |
|-----------------------------------------------------|-----------------|
| PulseAudio / PipeWire socket (`$PULSE_SERVER`, else `$XDG_RUNTIME_DIR/pulse/native`, else `/run/user/<uid>/pulse/native`) | Bind-mounted at the same path, with `PULSE_SERVER` pointed at it. The auth cookie (`$PULSE_COOKIE`, else `~/.config/pulse/cookie`) comes along read-only when present. Only the unix-socket form of `$PULSE_SERVER` is bindable: if yours names a remote `tcp:` server, arbox treats it as "no socket" rather than silently substituting a local one. |
| ALSA devices `/dev/snd`                             | `--device /dev/snd`, plus `--group-add` for the group owning those nodes — `--user UID:GID` drops the host user's supplementary groups, so without it the mode-0660 device nodes stay unopenable. |

The socket route is the normal one on a desktop session and needs no device
access at all. `--audio` fails immediately (before any image build) when the
host has neither — a headless box, a session with no sound server running, or
a nested container without `/dev/snd`. `arbox status` reports what it can see:

```
audio:   sound server socket /run/user/1000/pulse/native (bound only with --audio or --voice)
```

The image ships the userspace side: `sox` (its `rec`/`play` front-ends are
what `/voice` records with), `alsa-utils` and `pulseaudio-utils` for poking at
devices, an ALSA config that routes the default PCM through PulseAudio with a
fallback to real hardware, so ALSA-only callers work in either mode, and the
ALSA and PulseAudio headers (`libasound2-dev`, `libpulse-dev`) so audio apps
build inside the box — `cpal`, `rodio`, `kira`, Bevy's audio, `alsa-sys`, and
`libpulse-binding` all need them at link time. Apps that talk to PipeWire
natively (bypassing its PulseAudio compatibility socket) are not covered: the
`pipewire-0` socket is not bound and `libpipewire` is not in the image.

`--audio` and `--voice` are Linux-only. Both error out immediately on Windows and macOS,
since Docker Desktop has no way to hand host sound devices to a Linux
container on either platform.

### USB serial (`--serial`)

No serial port reaches the container by default. Pass `--serial` (before
any launch verb) to bind the host's USB serial devices in — what you need to
flash and monitor a microcontroller dev board (ESP32, RP2040, STM32 Nucleo,
Arduino…) from inside the sandbox:

```bash
arbox --serial bash                          # every /dev/ttyUSB* + /dev/ttyACM*
arbox --serial-dev /dev/ttyACM0 claude       # just this one board
arbox --serial-dev /dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_* run cargo run --release
```

`--serial` auto-detects and binds every `ttyUSB<n>` (CP210x / CH340 / FTDI
bridges) and `ttyACM<n>` (CDC-ACM: the native USB-Serial-JTAG on ESP32-S3,
C3, C6, H2, and most Arduino-style boards) node. `--serial-dev PATH`
(repeatable, implies `--serial`) narrows that to the named nodes and accepts
`/dev/serial/by-id/...` symlinks, which resolve to the real node. Legacy
`ttyS<n>` UARTs are never bound: every machine has those whether or not
anything is plugged in, and binding them would let `--serial` succeed on a
host with no board.

| Host thing                                | How it's passed |
|-------------------------------------------|-----------------|
| Each device node                          | `--device /dev/ttyUSB0`, plus `--group-add` for the group owning the node (`dialout`, read off the inode rather than assumed) — `--user UID:GID` drops the host user's supplementary groups, so without it the mode-0660 nodes stay unopenable. |
| The node's char-device major (188 for `ttyUSB`, 166 for `ttyACM`) | `--device-cgroup-rule "c 188:* rmw"`. Boards with a native USB-Serial-JTAG (S3/C3) drop off the bus when they enter download mode mid-flash. If the board comes back under the same name the existing node keeps working; if it comes back as `ttyACM1`, the rule lets you `sudo mknod /dev/ttyACM1 c 166 1` inside the container instead of relaunching. |
| udev database `/run/udev`                 | Bind-mounted read-only when present, so libudev-based port enumeration (`espflash`, anything on `serialport-rs`) sees USB vendor/product ids and can pick the board by name. Without it those tools still work, but need an explicit `--port`. |

`--serial` fails immediately (before any image build) when the host has no
matching device, and `--serial-dev` fails when a path doesn't exist or isn't
a character device. Every launch prints what it bound, on stderr so piped
`arbox run` output stays clean:

```
arbox: serial devices bound: /dev/ttyACM0, udev db /run/udev read-only
```

`arbox status` reports what it can see:

```
serial:  /dev/ttyACM0 (bound only with --serial)
```

The image ships the userspace side: `libudev-dev` (so `cargo install
espflash` builds in the box), `dfu-util` for ESP32-S2/S3 DFU flashing, and
`picocom` as a plain serial terminal. Networking is unchanged, so Wi-Fi
debugging, mDNS discovery, OTA uploads, and `espflash monitor` all behave as
they do on the host.

`--serial` is Linux-only. It errors out immediately on both Windows and macOS,
since Docker Desktop's Linux VM has no USB passthrough on either platform.

#### ESP32 toolchains

The flashing tools are ordinary cargo installs and land in `~/.cargo/bin`,
which is already shared with the container:

```bash
cargo install espflash cargo-espflash ldproxy
```

The compiler side is host work, because `~/.rustup` is mounted read-only:

- **RISC-V chips (C3, C6, H2)** build with the stock toolchain. On the host,
  `rustup target add riscv32imac-unknown-none-elf` (or `riscv32imc-` for the
  C3) and `rustup component add rust-src`; the container sees both through the
  existing mount.
- **Xtensa chips (ESP32, S2, S3)** need Espressif's forked toolchain. Run
  `espup install` on the host — it installs the `esp` toolchain into
  `~/.rustup` and the Xtensa GCC alongside it, both of which flow in through
  the read-only mount — and `source ~/export-esp.sh` inside the box before
  building, so `LIBCLANG_PATH` and `PATH` point at them.
- **`std` projects on ESP-IDF** (`esp-idf-sys`) additionally write several
  gigabytes of SDK and a Python venv under `~/.espressif`, which is not one of
  arbox's persisted mounts. Add `--rw ~/.espressif` so that survives across
  launches. Bare-metal `no_std` projects on `esp-hal` avoid this entirely.

### SSH agent (`--ssh-agent`)

No SSH credential reaches the container by default: nothing under `~/.ssh`
is mounted. Pass `--ssh-agent` (before any launch verb) to bind the host's
ssh-agent socket in, along with your `known_hosts` and `config`, so `git`
over SSH and plain `ssh` authenticate with the keys your agent already holds
and trust the hosts you already trust:

```bash
arbox --ssh-agent bash                       # then: ssh-add -l && git push
arbox --ssh-agent --mount-claude claude      # claude that can push to SSH remotes
arbox --ssh-agent run git fetch --all
```

| Host thing                               | How it's passed |
|------------------------------------------|-----------------|
| Agent socket (`$SSH_AUTH_SOCK`, absolute paths only) | Bind-mounted at the same path, with `SSH_AUTH_SOCK` pointed at it. Works with OpenSSH's `ssh-agent`, gnome-keyring / gcr, and a forwarded agent (`ssh -A`) alike. |
| `~/.ssh/known_hosts` | Bind-mounted read-only, so hosts you already trust are trusted inside. Skipped if missing. |
| `~/.ssh/config` | Bind-mounted read-only, so `Host` aliases and per-host settings apply. Skipped if missing. |

The private keys stay on the host; the container can only ask the agent to
sign. That is still the full power of the key while the container runs, and
the protocol has no read-only mode — a client can also add keys or wipe the
agent (`ssh-add -D`). For a narrower grant, load only the key you want into a
separate agent and point `SSH_AUTH_SOCK` at it for that launch. An agent that
confirms each use (`ssh-add -c`) prompts on the host as usual.

Each file is bound on its own, not the `~/.ssh` directory, so private key
files next to them stay on the host. Both are read-only because each
changes what your host's ssh does next: a `ProxyCommand` or `Match exec`
written to `config` would run on the host, and an `@cert-authority` line in
`known_hosts` would make it trust an attacker's keys for every server.
Accepting a new host key inside the container still connects (ssh warns
`Failed to add the host to the list of known hosts`), but the key is
forgotten on exit, and an agent with no TTY can't accept one at all: add new
hosts on the host first (`ssh-keyscan HOST >> ~/.ssh/known_hosts`, or
connect once). `Include` targets and `IdentityFile` paths named in `config`
are not mounted: included files are missing inside, and key files are meant
to be served by the agent instead.

`--ssh-agent` fails immediately (before any image build) when
`$SSH_AUTH_SOCK` is unset, relative, or names nothing. `arbox status` reports
what it can see:

```
ssh:     agent socket /run/user/1000/keyring/ssh, /home/you/.ssh/known_hosts (ro), /home/you/.ssh/config (ro) (bound only with --ssh-agent)
```

`--ssh-agent` is Linux-only. It errors out immediately on both Windows and
macOS.

### Wayland windows (`--mount-wayland`)

When the host has a Wayland session, its compositor socket is bound into the
container by default, so GUI programs inside open real windows on your
desktop and claude's image paste (`wl-paste --type image/png`) works:

```bash
arbox run cargo run                      # an egui / iced / Bevy app opens a window
arbox --no-mount-wayland claude          # no display, no clipboard in the box
arbox --mount-wayland run cargo run      # same as the default, but a missing
                                         # session is an error, not a skip
```

Two options control it on any launch verb: `--no-mount-wayland` withholds
the socket, and `--mount-wayland` spells the default out — useful in scripts
that must not silently run headless, since the bare default skips the mount
when there is no session (a headless box still has to be able to run `arbox
claude`).

For `arbox codex`, interactive Wayland sessions automatically run Codex behind
a small pseudoterminal proxy that handles **Ctrl+V** through `wl-paste`. Every
other byte passes through untouched, so terminal scrollback, mouse selection,
and resizing work as usual. Text pastes normally;
PNG/JPEG images are saved in `~/.codex/arbox/clipboard/` and attached to the
current prompt. Those files persist through the existing Codex state mount,
including `--profile` isolation. With `--no-mount-codex`, they are ephemeral.
Wait for Codex to finish starting before pasting. This works around Codex's
native clipboard reader requiring Wayland protocols that GNOME does not expose.

Piped input/output, help/version requests, known noninteractive commands
(such as `arbox codex exec`), and launches without Wayland run Codex directly.
`arbox --no-mount-wayland codex` also skips the wrapper. The wrapper adds no
host mounts and uses the image's existing Python and wl-clipboard packages.
It does not change Codex's `/copy` command.

What gets bound:

| Host thing                                          | How it's passed |
|-----------------------------------------------------|-----------------|
| Wayland socket (`$WAYLAND_DISPLAY`, resolved against `$XDG_RUNTIME_DIR` when relative) | Bind-mounted at the same path, with `WAYLAND_DISPLAY` set to that absolute path so libwayland connects to it directly. Only the socket file — the rest of the host runtime dir (D-Bus session bus, keyring socket) stays on the host. |
| — | A private tmpfs at `/run/arbox-runtime`, owned by your uid and mode 0700, becomes the container's `XDG_RUNTIME_DIR`. GTK, Qt and SDL require one; winit apps don't care. |

Wayland only. The X11 socket is never mounted. The reason is the isolation
model: an X11 client can read every other window's keystrokes and pixels,
while a Wayland client sees only its own surfaces — which is what makes
handing an agent a display by default tolerable at all. The practical
consequence is that X11-only toolkits (tkinter,
OpenCV's `imshow`, an Electron or Chromium window without
`--ozone-platform=wayland`) don't work in here; winit, GTK 4, Qt 6, SDL 2 and
everything built on them do.

The image ships the userspace side: the Wayland client libraries, Mesa's GL
and Vulkan drivers **including their software rasterizers** (llvmpipe and
lavapipe), fontconfig and a cursor theme, GTK 4 and libadwaita with their dev
headers for gtk-rs builds, the xkbcommon X11 dev library that some crates
link even on Wayland, and `eglinfo` / `vulkaninfo` to check what an app
will get. So a window works with no GPU passthrough at all — `--gpu`
makes it fast, it doesn't make it possible.

Two Rust-side gotchas worth knowing: Bevy's default features enable X11 only,
so a Bevy project must turn on its `wayland` cargo feature or it will fail to
find a display; and GNOME has no server-side decorations, so winit draws its
own title bar (which is why fontconfig is in the image).

`arbox status` reports what it can see:

```
wayland: socket /run/user/1000/wayland-0 (bound by default; --no-mount-wayland to withhold)
```

The mount is Linux-only. On Windows and macOS there is no host compositor for
Docker Desktop's VM to reach, so the default silently binds nothing and
`--mount-wayland` errors out immediately.

### GPU (`--gpu`)

No GPU reaches the container by default. Pass `--gpu` (before any launch
verb) to bind the host's DRM render nodes in, so that GL and Vulkan inside
run on the hardware instead of Mesa's software rasterizers:

```bash
arbox --gpu run cargo run           # hardware-rendered window
arbox --gpu bash                    # then: vulkaninfo --summary
```

What gets bound:

| Host thing                                          | How it's passed |
|-----------------------------------------------------|-----------------|
| The render nodes under `/dev/dri` (`renderD*`)      | `--device` per node, plus `--group-add` for the group owning them (`render`) — `--user UID:GID` drops the host user's supplementary groups, so without it the mode-0660 nodes stay unopenable. A wildcard `--device-cgroup-rule` on the DRM major keeps a node reachable if it re-enumerates. |

The `card*` (primary) nodes are never bound. They add kernel modesetting and
DRM master to what a render node offers, and while your compositor holds
master a container process can't take it, the moment it is free — a VT
switch, a compositor crash — a process holding the card node could grab it
and scan out or read framebuffers. Mesa on Wayland does every GL, Vulkan and
VA-API operation through the render node, so card access would buy nothing.

Why it is opt-in when the display is not: a render node exposes the DRM
driver's ioctl surface — i915 and amdgpu are among the largest and most
CVE-prone drivers in the kernel, and an exploitable bug there is a container
escape — and it shares GPU memory, which drivers zero far less rigorously
than the CPU side (the LeftoverLocals research read other processes' data
out of GPU-local memory on several vendors' parts). Neither is a reason to
never use it; both are reasons an `arbox claude` session that isn't doing
graphics shouldn't carry it. Note also that `--group-add` grants access
inside even when your host user isn't in `render` on the host.

This covers every GPU Mesa drives — Intel, AMD, virtio in a VM, nouveau —
because the userspace drivers are in the image and the nodes are all the
container needs.

#### NVIDIA

NVIDIA's proprietary driver is different: Mesa has no driver for it, and its
userspace libraries (`libnvidia-glcore`, the EGL and Vulkan ICDs, `libcuda`)
must match the host kernel module version exactly, so they cannot be baked
into the image. The [NVIDIA Container
Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
injects them at `docker run` time instead, and `--gpu` drives that when the
toolkit is installed: it passes `--gpus all` with
`NVIDIA_DRIVER_CAPABILITIES=all`, which turns on graphics and display (the
EGL/Vulkan ICDs and the Wayland EGL platform) on top of the toolkit's default
compute-only set. Any Mesa render nodes on the same host (a hybrid laptop's
iGPU) are bound alongside.

`--gpu` probes for the three pieces — an NVIDIA display device on the PCI
bus, the kernel driver (`/dev/nvidiactl`), and the toolkit's runtime hook on
`PATH` — and when one is missing it **refuses to launch and prints the
install commands** for exactly that piece, rather than silently handing over
a lavapipe container that looks like it worked:

| Host state | What `--gpu` does |
|------------|-------------------|
| No NVIDIA device | Mesa path only, as above. |
| Card present, no driver loaded | Fails: run `sudo ubuntu-drivers install` and reboot. RTX 50-series needs driver 570+ with the open kernel modules. A card driven by nouveau is a Mesa GPU and needs nothing. |
| Driver loaded, toolkit missing | Shows a one-keypress menu on a terminal (see below); without one, fails and prints the by-hand steps: `apt-get install nvidia-container-toolkit`, the NVIDIA apt repository setup when the release lacks the package, `nvidia-ctk runtime configure --runtime=docker`, the docker restart, and the `docker run --gpus all ubuntu nvidia-smi` check. |
| Driver and toolkit present | `--gpus all`, plus the Mesa nodes if any. |

The check happens before any image build, and `arbox status` shows the same
diagnosis on its `gpu:` line, so a host that has the card but not the
toolkit says so before you reach for the flag. Blackwell cards (RTX 50-series)
need driver 570 or newer; the probe reports whatever version the kernel has,
it does not gate on it.

When `--gpu` is run from a terminal and the only missing piece is the
toolkit, arbox stops and asks:

```
==== arbox: NVIDIA GPU found, but it cannot reach the container ====

  NVIDIA driver 595.91.07 is loaded on this host, but the NVIDIA Container Toolkit is not installed,
  so docker has no way to hand the GPU over.

  (1) print installation instructions and exit

  (2) install it now
      restarts as `arbox install-nvidia-container-toolkit` (apt via sudo)

  (q) exit

  press [1/2/q]:
```

A single keypress answers it, no Enter needed. Headings and step markers are
coloured when stderr is a terminal; `NO_COLOR` or `TERM=dumb` turns that off.
Choice (2) `exec`s the process into the `install-nvidia-container-toolkit`
verb, which is also runnable directly. It lists its steps up front, prints a
`step N/M` heading and the exact `sudo` command line before each one, runs it
with your stdio attached (so sudo can prompt), re-probes when done,
and then tells you to **re-run your `arbox --gpu ...` command** — it does not
re-launch it. The package comes from Ubuntu's own archive when the release
carries it (`nvidia-container-toolkit` is in universe from the series after
26.10 — `apt-cache policy nvidia-container-toolkit` shows a Candidate), and
from NVIDIA's repository at `nvidia.github.io/libnvidia-container` otherwise,
where the keyring and source list are set up exactly as NVIDIA's install
guide describes. Choice (2) is Ubuntu-only; other distros see (1) and (q). A
non-interactive session skips the menu and gets the printed steps as the
error. arbox never runs `sudo` from inside a launch.

Two NVIDIA-specific caveats. The toolkit mounts driver libraries from the host
filesystem and exposes the full `/dev/nvidia*` device set, which is a larger
grant than a single render node, so the same opt-in reasoning applies with
more force. And the image carries no CUDA toolkit: CUDA *runtime* libraries
come in from the host via the toolkit, so prebuilt CUDA programs and
`nvidia-smi` work, but compiling CUDA code needs `nvcc` added to the image.

#### Failure modes and status

`--gpu` fails immediately when the host has no render node and no usable
NVIDIA path — a VM without a virtual GPU, or a headless box with no display
driver loaded. It does not need a display: compute-only use (a wgpu or Vulkan
compute test, video transcoding through VA-API, CUDA) works under
`--no-mount-wayland` too. `arbox status` reports what it can see:

```
gpu:     /dev/dri/renderD128 (bound only with --gpu)
gpu:     NVIDIA driver 580.65.06 via container toolkit + /dev/dri/renderD128 (bound only with --gpu)
gpu:     /dev/dri/renderD128 (bound only with --gpu); NVIDIA driver 580.65.06 present but the container toolkit is missing — `arbox --gpu` explains
```

`--gpu` is Linux-only. It errors out immediately on both Windows and macOS,
since Docker Desktop's VM has no DRM passthrough on either.

### Sandboxed checks (`--check-runner`)

`arbox --check-runner` lets the session run target code — builds, tests,
fixtures — in a throwaway container per command, instead of in the session
container that holds your agent's credentials.

#### Why

An agent has to run the code it works on, and running a project runs more
than the project. `cargo test` executes every `build.rs` and proc macro in
the dependency tree before it reaches a test; `npm test` runs whatever the
package scripts say. In a plain `arbox claude` session all of that executes
in the agent's own container, with everything the agent has:

- **The agent's login.** `~/.claude` is mounted read-write.
- **The network.** Host networking, so a stolen login can be sent anywhere.
- **Write access to the workspace and `~/.cargo`.** Enough to plant
  something that runs later, in the next build or in your host shell.

That is the accepted trade-off for a project you trust. It is a poor one
when you cannot vouch for the code: auditing someone else's repository,
reviewing an external pull request, trying an unfamiliar dependency, or
feeding a parser hostile fixtures. One malicious build script is enough.

With `--check-runner` the agent stays where it is, and each command it hands
to `arbox-check run` goes to a separate container that has none of the
three: no network, no credentials, and nothing writable except its own
scratch dir and a private `/tmp`. The code still builds and its tests still
run; there is nothing for it to steal and nowhere to send it.

The flag changes where target code runs, not what the agent can do. The
agent keeps its login and the network, and it uses the runner only when told
to. This protects against code that is executed, not against instructions
the agent reads in the repository.

#### Example: testing a repository you do not trust

By hand first, from a shell in the sandbox:

1. Start a session with the runner. arbox options go before the verb:

   ```bash
   cd ~/code/third-party-project
   arbox --check-runner bash
   ```

2. Download the dependencies. Checks have no network, so whatever a build
   needs must already be on disk:

   ```bash
   cargo fetch          # downloads into ~/.cargo; compiles nothing
   ```

3. Run the tests in a check:

   ```bash
   arbox-check run --scratch t1 --cwd "$PWD" -- cargo test
   ```

   Output streams back and the exit status is the command's own, as if it
   had run in place. `--cwd` puts the check in the project; without it a
   check starts in its scratch dir. The workspace is read-only, so build
   output goes to the scratch dir, where `CARGO_TARGET_DIR` points.

4. Read what the check wrote. The session sees every scratch dir read-only:

   ```bash
   ls "$ARBOX_CHECK_SCRATCH_ROOT/t1"
   ```

5. Try the walls. The first three fail, the last succeeds:

   ```bash
   arbox-check run --scratch t1 -- curl -sS -m 5 https://example.com   # no network
   arbox-check run --scratch t1 -- ls ~/.claude                        # no credentials are mounted
   arbox-check run --scratch t1 --cwd "$PWD" -- touch planted          # the workspace is read-only
   arbox-check run --scratch t1 -- touch kept                          # the scratch dir is writable
   ```

   [`arbox-check verify`](#verifying-the-sandbox-arbox-check-verify) runs
   these tests and many more in one command.

With an agent, start `arbox --check-runner claude` instead and tell it to use
the runner; nothing makes it do so on its own. In the first prompt, for
example:

> Run every build, test, and script from this repository through
> `arbox-check run --scratch <id> --cwd <dir> -- <command>`, never directly.
> Fetch dependencies first; checks have no network. `arbox-check describe`
> lists what the sandbox allows.

#### The check container

```bash
arbox --check-runner claude
# inside, the agent (or you) runs:
arbox-check run --scratch h1 --cwd "$PWD" -- cargo test
arbox-check run --scratch h1 --cwd "$PWD/crates/core" --timeout 120 -- cargo test parser
printf 'fixture' | arbox-check run --scratch h2 -- sh -c 'cat > input && ./parse input'
arbox-check describe
```

Each `arbox-check run` starts a sibling container from the session's image,
built by the host `arbox` process from a fixed template:

| | |
|---|---|
| Network | none (`--network none`; a private loopback only) |
| Host names | none resolve: there is no DNS. `--host NAME` maps a name to the check's own loopback |
| Read-only | the workspace, an out-of-tree git common dir, `~/.rustup`, `~/.cargo`, any `--check-ro` dir, the image's root filesystem |
| Writable | the check's scratch dir `~/.arbox/checks/<session>/<id>/` (`HOME` is `<scratch>/home`, `CARGO_TARGET_DIR` is `<scratch>/target`) and a private 512 MiB `/tmp` |
| Working directory | the check's scratch dir, or `--cwd DIR` for a directory inside the workspace or the scratch |
| Not present | agent state and credentials, `~/.gitconfig`, the Wayland and audio sockets, devices, the runner socket |
| Environment | the image's defaults, `HOME`, `LANG`, `CARGO_NET_OFFLINE=true`, `CARGO_TARGET_DIR`, and `--env NAME=VALUE`; nothing from the session or the host |
| Privileges | your uid:gid, all capabilities dropped, `no-new-privileges` (the image's sudo cannot elevate) |
| Limits | memory 2048 MiB, 512 processes, 2 CPUs, 600 s, 1 GiB per file by default; a request may raise them up to 8192 MiB, 4096 processes, the host's cores, and 3600 s |
| `--browser` | 4096 MiB and 2048 processes by default, and a 1 GiB `/dev/shm`, for headless Chromium and Firefox from the image's Playwright |

At most four checks run at once; more wait for a slot. Every check is a
separate container with its own cgroup, PID namespace, `/tmp` and loopback,
so parallel checks cannot see, starve, or out-of-memory each other or the
session. `arbox-check` streams the check's output, forwards stdin when it is
not a terminal, and exits with the check's status; a timeout exits 124, an
out-of-memory kill 137, and a refused request 125. The protocol and threat
model are in [src/arbox-check.md](src/arbox-check.md).

Checks with the same `--scratch` id share that dir, so one id's build cache
carries over between its own checks. The session sees every scratch dir
read-only, which is how it reads a check's output. Only checks can write
there, so the session cannot plant a symlink that the runner would then
mount. When the session ends, its check containers and scratch dirs are
removed; `--keep-scratch-dirs` keeps the scratch for post-mortem debugging
and prints where it is. If `arbox` itself is killed, `arbox clean` removes
what the session left behind.

Dependencies are not fetched: a check can use only what is already present,
such as crates in the `~/.cargo` registry or an existing `node_modules`. Disk
use in scratch is capped per file only.

Browser tests run headless with `--browser`. A dev server the test starts
listens on the check's own loopback, so server, browser, and page share that
one container and its memory cap.
[Checking the browser](#checking-the-browser) shows how to run a project
that way and take a screenshot of it.

`--check-runner` is Linux-only. It errors out immediately on Windows and
macOS. `arbox status` shows it on its `checks:` line.

#### More read-only dirs for checks (`--check-ro`)

A check sees the workspace and the Rust toolchain and nothing else of your
host. A tool that keeps what it needs somewhere else, such as runtimes it
downloaded into `~/.local/share`, finds nothing there. `--check-ro PATH`
(repeatable, before the verb, only with `--check-runner`) mounts a host
directory read-only at the same path in every check of the session:

```bash
arbox --check-runner --check-ro ~/.local/share/approck claude
```

You choose the directories when the session starts. A request from inside
cannot add or change one, and the session container itself gets nothing from
this flag. Every launch prints what it resolved, on stderr:

```
arbox: read-only in every check: /home/jason/.local/share/approck
```

Target code can read everything under a `--check-ro` dir, so a launch stops
before any image build when the path:

- is missing or not a directory;
- is the home directory or contains it;
- is, contains, or lies inside a credential or agent-state path: the agents'
  state dirs, the wrangler and gh config dirs, `~/.gitconfig`, `~/.ssh`,
  `~/.arbox`;
- lies inside a directory the session can write (the workspace, `~/.cargo`,
  a `--rw` path). The session could swap such a path for a symlink before a
  check starts, and Docker would then mount whatever the symlink points to.

That list knows arbox's own credential paths, not every secret on your
machine: name only directories you would hand to untrusted code.

A check's `HOME` is its scratch dir, so a tool that looks for the directory
under `$HOME` has to be pointed at it, usually with one `--env`:

```bash
arbox-check run --scratch t1 --cwd "$PWD" --env XDG_DATA_HOME="$HOME/.local/share" -- <command>
```

#### Checking the browser

To see that a browser works inside the sandbox, run the project itself in a
check and take a screenshot of it. Use the project's own server, not a
stand-in that serves its files: the point is to see the real application
answer. Server and browser have to share one check, because every check has
its own loopback. From a `--check-runner` session, in the project's
directory:

1. Start the server and take the screenshot in one check. Fill in the
   command that starts the project and the port it listens on:

   ```bash
   arbox-check run --scratch web --browser --cwd "$PWD" -- sh -c '
     <start command> >"$HOME/server.log" 2>&1 &
     for _ in $(seq 60); do
       curl -fs -o /dev/null http://127.0.0.1:<port>/ && break
       sleep 0.5
     done
     playwright screenshot --browser chromium http://127.0.0.1:<port>/ "$HOME/page.png"'
   echo "exit status: $?"
   ```

   Exit status 0 means the server started, the browser reached it, and a
   picture was written. In a check `HOME` is `<scratch>/home`.

2. Confirm the picture exists, and read the server's log when it does not.
   The session sees the scratch dir read-only:

   ```bash
   ls -l "$ARBOX_CHECK_SCRATCH_ROOT/web/home"     # page.png and server.log
   ```

3. Look at the picture; it should show the project's own start page. The
   path is the same on the host while the session runs, so an image viewer
   there can open it. To keep the picture, copy it into the workspace:
   scratch dirs are removed when the session ends, unless it was started
   with `--keep-scratch-dirs`.

   ```bash
   cp "$ARBOX_CHECK_SCRATCH_ROOT/web/home/page.png" .
   ```

What usually stops a project from starting in a check:

- **Missing dependencies.** Nothing is downloaded; install them before the
  session.
- **Writes beside the source.** The workspace is read-only. A server that
  writes a cache or build output next to its code needs the project copied
  into the scratch dir inside the check, and started there.
- **A build step.** Build in an earlier check with the same `--scratch` id,
  so the server starts within the wait.
- **Settings from the environment.** Nothing is inherited; pass each one
  with `--env NAME=VALUE`.
- **Another service.** A database or backend has to start in the same
  check: there is no network to reach one elsewhere, and no Docker to start
  one as a container. The image carries PostgreSQL 17 with pgvector, Redis,
  and RustFS for this (`initdb`, `pg_ctl`, `postgres`, `redis-server`,
  `rustfs`). Keep the data directory in scratch, so the load runs once per
  `--scratch` id, and listen on `127.0.0.1` only.
- **A host name.** A check has no DNS, so a server that has to be reached by
  name, such as the host its TLS certificate is issued for, does not resolve.
  `--host NAME` (repeatable) maps the name to the check's own loopback:
  `arbox-check run --host app.example.test ...`.

With an agent, the same as one prompt:

> Check that this project runs in the sandbox browser. First read its own
> files and tell me the command that starts it, the port it listens on, and
> what it needs to start. Then, in one `arbox-check run --browser` with
> `--cwd` set to the project, start the project's own server in the
> background (not a stand-in static server), wait for its port, and take a
> screenshot with `playwright screenshot --browser chromium`, written under
> `$HOME`. Read the PNG and tell me what it shows. If the server does not
> start, show me its log and say what is missing.

`arbox-check verify --browser` tests the browser without a project: it
serves a static page inside a check and takes a screenshot of it in Chromium
and Firefox.

#### Verifying the sandbox (`arbox-check verify`)

`arbox-check verify` checks that the controls above actually hold on your
host, by testing them rather than reading configuration. Docker version,
kernel, cgroup setup and AppArmor all vary between hosts.

```bash
arbox --check-runner run arbox-check verify             # from the host, one line
arbox --check-runner run arbox-check verify --browser   # also Chromium and Firefox
arbox-check verify                                       # inside any --check-runner session
```

It first checks that the session sees the checks root read-only, then starts
real checks through the normal request path:

- A probe check that inspects itself:
  - network: interfaces, outbound TCP, DNS, loopback;
  - filesystem: the read-only mounts and root filesystem, writable scratch,
    the `/tmp` size, other checks' scratch dirs;
  - what must be absent: credentials and agent state, socket files, devices,
    and any env var not on the expected list;
  - privileges: capabilities, `no_new_privs`, seccomp, AppArmor, the uid,
    `sudo`;
  - limits: the cgroup values, `RLIMIT_FSIZE`, and its own PID namespace.
- Checks that trip each limit: a 2-second timeout, a 64 MiB memory cap, a
  32-process cap.
- With `--browser`: a probe of a `--browser` check (including `/dev/shm`),
  and a screenshot of a loopback page in both browsers.

It prints one `PASS` / `FAIL` / `SKIP` line per check. The exit status is 0
when nothing failed, 1 otherwise, and 125 when the session has no runner.
`SKIP` means a probe does not apply on this host, for example with AppArmor
off or swap accounting disabled. A socket file inside the workspace or
another read-only mount counts as a failure (for example git's fsmonitor
daemon at `.git/fsmonitor--daemon.ipc`), because a read-only mount does not
stop `connect()`: a check could reach that host process.

#### Recipe: Cloudflare's security-audit skill

The [security-audit skill](https://github.com/cloudflare/security-audit-skill)
executes target code (build probes, hunting checks, candidate validation)
only inside a sandbox with no external network, an allowlisted environment,
a read-only target and toolchain, scratch-only writes, and resource limits.
Without one it keeps every lead that needs execution as `needs_validation`.
`arbox-check` provides those controls. To audit one project:

1. Install the skill where the agent finds it. For Claude Code that is
   `~/.claude/skills/security-audit/`, which `arbox claude` mounts with the
   rest of `~/.claude`.

2. On the host, in the project to audit, check once that the sandbox holds
   on this machine, then start the session:

   ```bash
   mkdir -p ~/security-audit-skill
   cd ~/code/some-project
   arbox --check-runner run arbox-check verify
   arbox --check-runner --rw ~/security-audit-skill claude
   ```

   `--rw ~/security-audit-skill` keeps the skill's default output dir
   (`~/security-audit-skill/<repo>/run-<N>`), which is not otherwise mounted
   and would be lost when the container exits.

3. Ask for the audit and name the sandbox in the first prompt:

   > /security-audit Run a full security audit of this codebase. Run all
   > target code only through
   > `arbox-check run --scratch <agent-id> --cwd <dir> -- <command>`, and
   > read `arbox-check describe` for the sandbox controls. Use each hunter's
   > or verifier's agent id as its `--scratch` id.

   The skill is guidance by default: it runs its whole workflow and writes a
   report only when asked explicitly for an audit, so say "full". Its default
   profile is `standard`. For a first look, add "profile quick", or name the
   paths or the diff to audit; both report partial coverage.

4. Read the results on the host, in
   `~/security-audit-skill/<repo>/run-<N>/`: `REPORT.md` first, with the
   records behind it in `findings.json`.

Two cases need more in the first prompt:

- **One project in a monorepo.** Start the session in the project's
  directory. The workspace is the git toplevel, so the whole repository is
  mounted, and the skill audits all of it unless the prompt scopes the run:
  "Run a full security audit of `apps/web` only". The report then lists the
  rest as out of scope.

- **A project that runs in a browser.** Tell the skill how to start it and
  how a browser check has to be built in this sandbox. Add to the prompt:

  > The app in `apps/web` starts with `<start command>` and listens on
  > `127.0.0.1:<port>`. For a browser check, use one
  > `arbox-check run --browser` whose command starts that server in the
  > background (the project's own server, not a stand-in static server),
  > waits for the port, and drives headless Chromium with the image's
  > `playwright`. Server and browser must share one check: each check has
  > its own loopback. Pipe scripts in on stdin and write screenshots under
  > `$HOME`. If the server has to write beside its source, copy the project
  > into the scratch dir inside the check and start it there.

  [Checking the browser](#checking-the-browser) has the shape of such a
  check and what usually stops a project from starting in one. Run it once
  by hand before the audit.

How the pieces fit:

- Each agent's scratch is `$ARBOX_CHECK_SCRATCH_ROOT/<id>/`, read-only from
  the session; the skill's promotion step copies evidence from there into
  its own `agents/<id>/artifacts/`. Input fixtures go in on stdin.
- Parallel hunters cannot interfere: each check has its own container,
  cgroup limits, `/tmp`, and loopback.
- Nothing downloads dependencies: the skill does not fetch them and checks
  have no network. A check that needs a build can run only when its
  dependencies are already on disk.

### Auth profiles (`--profile`)

By default each agent uses its standard host location, so arbox shares your
normal login, history, and memories with the host. Pass `--profile <NAME>`
(before any launch verb) to run a *second* subscription concurrently under
a fully self-contained state tree — handy when you want one box on your work
plan and another on a personal plan at the same time.

A profile sources each agent's **entire state tree** from
`~/.arbox/profiles/<NAME>/` while the container still sees the canonical path,
so auth and history always travel together and can never drift apart:

| Host source (profile `personal`)                      | Mounted in container as   |
|-------------------------------------------------------|---------------------------|
| `~/.arbox/profiles/personal/.claude`                  | `~/.claude`               |
| `~/.arbox/profiles/personal/.claude.json`             | `~/.claude.json`          |
| `~/.arbox/profiles/personal/.codex`                   | `~/.codex`                |
| `~/.arbox/profiles/personal/.config/opencode`         | `~/.config/opencode`      |
| `~/.arbox/profiles/personal/.local/share/opencode`    | `~/.local/share/opencode` |
| `~/.arbox/profiles/personal/.gemini`                  | `~/.gemini`               |
| `~/.arbox/profiles/personal/.config/antigravity`      | `~/.config/antigravity`   |
| `~/.arbox/profiles/personal/.grok`                    | `~/.grok`                 |

Everything inside that tree — credentials, sessions (so `--resume` works),
memories, settings, MCP config — is isolated to the profile and consistent
with its own auth. The trade-off is intentional: a profile does **not** share
memories or sessions with the default or with other profiles. Non-agent mounts
(the workspace, the Rust toolchain, read-only `~/.gitconfig`, and — under
`arbox wrangler` — wrangler's config dir) stay shared regardless of profile, since
neither git identity nor a Cloudflare account is tied to an agent
subscription.

The profile tree is created on first launch of each agent verb, for the agents
that launch actually mounts (their dirs are made and
`~/.arbox/profiles/<NAME>/.claude.json` is seeded with `{}` so the bind mounts
attach); then `/login` inside that box populates it.

```bash
arbox --profile personal claude          # first run: log in inside the box
arbox --profile personal claude --resume # resumes that profile's own sessions
arbox --profile personal status          # show the redirected mounts
```

`agy` is keyring / URL-code based, but because its whole `~/.gemini` and
`~/.config/antigravity` move into the profile tree, whatever it persists there
is isolated too. The default profile is unaffected — it keeps using your
standard host locations.

### Cloudflare / wrangler

`arbox wrangler ...` runs the wrangler baked into the image against your
current workspace, so **the host needs neither node nor wrangler installed**:

```bash
arbox wrangler dev
arbox wrangler deploy
arbox wrangler d1 execute my-db --command "select 1"
```

It is also the only verb that mounts wrangler's config dir, so a
`wrangler login` — on the host or from inside the box — carries over and
persists. Every other verb leaves that dir out of the mount list entirely, so
`arbox claude` and `arbox bash` hold no Cloudflare credential.

That is enough for the entire local development loop. `wrangler dev` runs your
Worker locally in `workerd`, and simulates KV, R2, D1, Durable Objects, Queues,
Cache, and service bindings on the machine, keeping their state in
`<project>/.wrangler/state/` inside the workspace mount. No login, no account
ID, no calls to Cloudflare. The same is true of `vitest` with
`@cloudflare/vitest-pool-workers`, and of driving `miniflare` directly.

```bash
arbox wrangler dev                        # local: workerd + simulated bindings
arbox --no-mount-wrangler wrangler dev    # …and provably no credential in the box
```

Credentials are only needed for commands that touch your account —
`wrangler deploy`, `tail`, `secret put`, `versions`, remote `d1`/`kv` writes,
and `wrangler dev --remote` — or for bindings with no local simulation:
Workers AI (`env.AI` is always remote), Browser Rendering, Vectorize, mTLS, and
(partly) Images. A Worker that binds one of those will reach for auth even in
local dev.

Understand what `arbox wrangler` shares. The OAuth token in that config dir is
refreshable and account-wide: its scopes include `workers:write`, `d1:write`,
`pages:write`, `zone:read`, `ssl_certs:write`, `secrets_store:write`, and
`containers:write`. Anything running in *that* container can deploy with it —
which is why no other verb gets it, and why `--no-mount-wrangler` exists for
runs that shouldn't touch your account.

For a narrower credential, use a scoped API token instead of an OAuth login:
create one in the dashboard (My Profile → API Tokens, the "Edit Cloudflare
Workers" template or narrower) and set `CLOUDFLARE_API_TOKEN` in the container
shell. It is scoped to one account, revocable, carries no refresh token, and
never lands in a file. No mount needed at all.

The mount source follows wrangler's own per-platform resolution, so it is the
same directory your host wrangler uses: a legacy `~/.wrangler` if you have one,
else `$XDG_CONFIG_HOME/.wrangler`, else `~/.config/.wrangler` on Linux,
`~/Library/Preferences/.wrangler` on macOS, and `%APPDATA%\xdg.config\.wrangler`
on Windows. The container side is always `~/.config/.wrangler`, since the
container is Linux and arbox forwards no XDG variables into it. The directory
is created on the first launch that mounts it so the bind mount attaches, and
it is shared across `--profile`s.

`arbox status` reports the state either way, under `state mounts:`:

```
  wrangler config: /home/jason/.config/.wrangler (bound only with `arbox wrangler` or --mount-wrangler)
```

#### Logging in from inside the container

Plain `wrangler login` opens a browser, which the sandbox has no way to do — it
spawns `xdg-open`, which isn't installed. Use either:

```bash
arbox wrangler login --device          # device flow; no callback server at all
arbox wrangler login --browser false   # prints the URL, keeps the callback alive
```

`--browser false` works because arbox runs with `--network host`, so the
callback server the container opens on `localhost:8976` is reachable from your
host browser. On Windows and macOS that requires Docker Desktop's opt-in
host-networking feature; `--device` avoids the question entirely.

Unauthenticated wrangler still sends telemetry on every command. Set
`WRANGLER_SEND_METRICS=false`, or `send_metrics = false` in the config, to turn
that off.

### GitHub / gh

`arbox gh ...` runs the `gh` baked into the image against your current
workspace:

```bash
arbox gh pr create --fill
arbox gh pr checks
arbox gh run watch
```

It is the only verb that mounts gh's config dir, so a `gh auth login` — on
the host or from inside the box — carries over and persists. Every other verb
leaves that dir out of the mount list entirely, so `arbox claude` and
`arbox bash` hold no GitHub credential. To let an agent open PRs and push,
say so:

```bash
arbox --mount-gh claude
arbox --mount-gh bash
```

Understand what that shares. The OAuth token in `hosts.yml` carries the
scopes `gh auth login` requested — by default `repo`, `read:org` and `gist` —
which means read and push access to every repository the account can reach,
private ones included. Anything running in *that* container can push with it.
For a narrower credential, set `GH_TOKEN` in the container shell to a
fine-grained personal access token scoped to the repositories at hand; gh
prefers it over the stored login, it never lands in a file, and no mount is
needed at all.

`git push` over HTTPS works inside the box when your host `~/.gitconfig`
(mounted read-only) names gh as the credential helper — what `gh auth setup-git`
writes — and the config dir is mounted. `setup-git` records the absolute path
of the gh that ran it, `/usr/bin/gh` for Ubuntu's or GitHub's apt package, so
the image links its gh there too. A host gh at any other path (snap, Homebrew,
`~/.local/bin`) writes that path instead, which doesn't exist in the box: point
the helper at `/usr/bin/gh`, or use a bare `!gh auth git-credential`, which
resolves on both sides. SSH remotes are a separate matter:
arbox mounts no SSH keys, and the agent socket (with `known_hosts` and
`config`) only under `--ssh-agent` (see
[SSH agent](#ssh-agent---ssh-agent)).

The mount source follows gh's own resolution, so it is the same directory
your host gh uses: `$GH_CONFIG_DIR` if set, else `$XDG_CONFIG_HOME/gh`, else
`~/.config/gh` on Linux and macOS and `%AppData%\GitHub CLI` on Windows. The
container side is always `~/.config/gh`. The directory is created on the
first launch that mounts it so the bind mount attaches, and it is shared
across `--profile`s.

`arbox status` reports the state either way, under `state mounts:`:

```
  gh config: /home/jason/.config/gh (bound only with `arbox gh` or --mount-gh)
```

#### Logging in from inside the container

`gh auth login` inside the box uses the device-code flow (there is no browser
to open, and gh notices), prints a one-time code and a URL, and stores the
resulting token in `hosts.yml` in the mounted config dir — the same file a
host gh with no keyring would use, so a host that keeps its token in the
system keyring instead will not see the container's login, and vice versa.
Log in on whichever side you use gh from, or run `gh auth login` in both.

### graphify

`arbox graphify ...` runs [graphify](https://pypi.org/project/graphifyy/)
(PyPI package `graphifyy`, pinned in the image) against the current
workspace, so nothing is installed on the host. It turns the repo into a
knowledge graph under `graphify-out/` in the workspace, and ships a Claude
Code skill that queries that graph instead of grepping raw files:

```bash
arbox graphify install          # skill -> ~/.claude/skills/graphify, registered in ~/.claude/CLAUDE.md
arbox graphify claude install   # this repo: a CLAUDE.md section + .claude/settings.json hooks
arbox graphify update .         # rebuild the graph from code; no model call
arbox claude                    # the skill and hooks are live here
```

It is the one non-agent verb that mounts agent state: Claude's `~/.claude` +
`~/.claude.json`, and no other agent's. `install` writes the skill there,
and a full `graphify extract` sends documents and media through the image's
`claude`, which needs that login. `--no-mount-claude` gives a run with no
credential at all, which is enough for `update .` and `extract . --code-only`.

The hooks `graphify claude install` writes call graphify by its absolute path
inside the image. A host claude opening the same repo has no graphify there,
so the hooks fail open: they are skipped silently rather than blocking.

## Windows Quirks

### Git Worktrees

On Windows, git worktrees require special handling because the `.git` file contains a path reference that doesn't work inside the container. **arbox automatically handles this** by:

1. Converting the absolute Windows path in `.git` to a relative path
2. Adding the container mount path to git's `safe.directory` config on launch
3. Removing the `safe.directory` entry when the container exits

This happens transparently when you launch any arbox command from a worktree,
so no manual setup or cleanup is needed.

If you want to manually view or manage safe.directory entries:

```bash
# View all safe.directory entries
git config --global --get-all safe.directory

# Remove a specific path
git config --global --unset safe.directory /mnt/c/Users/<username>/path/to/worktree

# Remove all entries
git config --global --unset-all safe.directory
```

### User ID/Group ID

On Windows, arbox uses a hardcoded UID and GID of `1000` for container processes, since Windows does not have Unix-style user and group IDs. This value is a standard default for the first non-root user in Linux container environments.

Files created inside the container will appear to be owned by UID/GID 1000 in the container, but on the Windows host they are owned by your Windows user account as expected. This allows the container to function as a normal Linux environment while keeping host file ownership correct.

## How it works

1. `host::detect()` reads UID/GID, passwd username/home, current directory,
   `$TERM`, and `/etc/os-release`. It also tries to resolve the git toplevel
   and common dir, but tolerates failure so non-launch verbs work outside a
   repo.
2. `host::require_supported_distro()` rejects non-Ubuntu hosts for now;
   launch verbs additionally call `host::require_git()` to demand a workspace.
3. `image::ensure_built()` derives the image tag from the host codename, uid,
   and an 8-char hash of the embedded Dockerfile, Codex wrapper, and
   `arbox-check` client
   (`arbox:<codename>-uid<uid>-<hash>`). When either file changes, the tag
   changes, so missing-image detection automatically triggers a rebuild on
   the next launch.
4. The Dockerfile starts from `ubuntu:<host-codename>` and is ordered around
   its one genuinely expensive layer, the ~700 MB Playwright browser
   download. Only that layer's hard prerequisites precede it: an apt layer
   holding the browsers' shared libraries, then pinned Node. The
   main apt set (build tools, database clients and servers, serial, audio
   and Wayland/Mesa GUI userspace, fonts, agent ergonomics) and
   the pinned uv, deno, bun, pnpm, wrangler, gh, graphify, and RustFS
   installs all come after (architecture chosen from BuildKit's
   `TARGETARCH`), so adding a package or bumping a tool leaves the browsers
   cached. Below that it bakes in the coding agents, mirrors the host
   user/group, and orders `PATH` so `/usr/local/bin` (the baked agents) wins
   over the host-mounted `~/.local/bin` — while `~/.cargo/bin` stays first
   for the rustup shims.
5. `launch::mount_specs()` builds the explicit bind-mount list for the
   workspace, git worktree metadata, Rust toolchain, the wrangler and gh
   config dirs and the state dirs `launch::select()` resolved for this verb —
   an agent verb's own agent, wrangler's config dir for `arbox wrangler`, gh's
   for `arbox gh`, Claude's for `arbox graphify`, nothing for
   `bash`/`run`/`playwright`/`deno` — adjusted by any
   `--mount-<name>` /
   `--no-mount-<name>` flags. Agent *binaries* are never
   mounted — they come from the image. With `--profile NAME` each agent's state
   tree is instead sourced from `~/.arbox/profiles/NAME/` (see
   [Auth profiles](#auth-profiles---profile)). User-supplied `--rw`/`--ro`
   paths are appended after canonicalization.
6. `docker run --rm -i --network host --user UID:GID --workdir <cwd>` runs
   the selected command with host-shaped paths and inherited stdio. `-t` is
   added only when stdin is an interactive terminal. The host Wayland socket
   and a private runtime tmpfs are added when the session has one, unless
   `--no-mount-wayland` (see
   [Wayland windows](#wayland-windows---mount-wayland)), `--gpu` adds
   `--device` for each `/dev/dri` render node (see [GPU](#gpu---gpu)),
   `--audio` / `--voice` adds the sound-server socket and/or `--device
   /dev/snd` (see [Audio](#audio---audio---voice)), `--serial` adds `--device` for each USB
   serial node (see [USB serial](#usb-serial---serial)), and `--ssh-agent`
   adds the agent socket plus `~/.ssh/known_hosts` and `~/.ssh/config`
   read-only (see [SSH agent](#ssh-agent---ssh-agent)). `--check-runner`
   starts the check runner and adds its socket and the read-only checks root
   (see [Sandboxed checks](#sandboxed-checks---check-runner)); `--check-ro`
   adds read-only dirs to the checks, not to this container.

## Customization

Most behavior is controlled by what's on your host:

- The image follows your host's Ubuntu codename from `/etc/os-release`.
- The container user and home directory come from `getpwuid_r`, not from
  `$USER` or `$HOME`.
- The current directory selects the git workspace to mount.
- Editing `src/Dockerfile`, `src/codex-wayland.py`, or `src/arbox-check.py` invalidates the cached image tag automatically;
  the next launch verb rebuilds with no extra flags.
- The agents (claude, codex, opencode, agy, grok) are pinned to `@latest` at build time,
  but Docker's layer cache keys on the literal `RUN` command — not on what
  `@latest` resolves to — so an unchanged Dockerfile keeps serving whatever
  agent versions were current when the layer was first built. `arbox update`
  busts just the agent layers (via the `AGENT_REFRESH` build-arg) to pull the
  newest versions; `arbox update --force` rebuilds the whole image from
  scratch.
- Add ad-hoc directories with `--rw`/`--ro` per-invocation; permanent
  additions belong in `launch::mount_specs`.

## Development

```bash
cargo build
cargo test
python3 -B -m unittest discover -s tests -p 'test_*.py'
cargo clippy --all-targets -- -D warnings
cargo fmt --check
```

The unit tests do not require Docker. End-to-end behavior requires an Ubuntu
host with Docker and the expected host config directories.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Bug reports and PRs welcome.

For security issues, see [SECURITY.md](SECURITY.md) and please don't open a
public issue.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) and
[NOTICE](NOTICE).

Unless you explicitly state otherwise, any contribution intentionally
submitted for inclusion in this work shall be licensed as above, without any
additional terms or conditions.
