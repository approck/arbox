# PLAN — `--check-runner`: one throwaway container per check

Goal: run Cloudflare's [security-audit skill](https://github.com/cloudflare/security-audit-skill)
in full-audit mode inside `arbox claude`, including the phases that execute
target code (reconnaissance build probes, hunting checks, candidate
validation, browser tests), with every sandbox control the skill requires.

Supersedes [PLAN-nested-sandbox.md](PLAN-nested-sandbox.md); its measurements
are summarized under [Rejected alternatives](#rejected-alternatives).

## Status legend
- ✅ done / verified
- ⬜ not started
- ❓ open question for the developer

---

## What the skill requires

The agent keeps its network (it needs the Anthropic API). Only
**target-controlled** processes — builds, tests, fixtures, fuzzers, browsers —
must run inside an OS-enforced sandbox with all of:

1. No external network; an isolated loopback is allowed.
2. An empty environment populated from an explicit allowlist, with
   scratch-local `HOME`, temp dirs, and caches.
3. Target and toolchain read-only.
4. Writes only to the assigned scratch; no credentials, sockets, shared
   services, or host home exposed.
5. Low CPU, memory, process, file-size, disk, and wall-clock limits.

Without them the skill keeps the lead as `needs_validation` and does a
source-only audit.

## Design

The agent never runs target code in its own container. It asks the host to
start a **separate, throwaway container per check**, next to the arbox
container, built by arbox from a fixed template:

```
host Docker daemon
├── arbox container   claude, network on, the usual mounts,
│                     + runner socket, + check scratch root (read-only)
├── check container   one per `arbox-check run`, deleted when it ends
└── check container   …parallel hunters each get their own
```

### Components

- **Runner** — a thread in the host-side `arbox` process, which already stays
  alive for the whole session (it blocks on `docker run`). It listens on a
  unix socket, validates each request, starts the check container, streams
  its output back, and reports how it ended. It stops with the session.
- **`arbox-check`** — client baked into the image (Python, shipped through
  `BUILD_FILES` in `src/dockerfile.rs` like `codex-wayland.py`, so it is part
  of the image hash). `arbox-check run --scratch ID [options] -- CMD...`
  sends the request, streams stdin/stdout/stderr, and exits with the check's
  exit code. `arbox-check describe` prints the enforced controls in the
  skill's terms, so reconnaissance can record that the sandbox exists.

### Host paths

- Socket: `~/.arbox/run/<session>/runner.sock` (dir mode 0700), bind-mounted
  into the arbox container at `/run/arbox/runner.sock`, with
  `ARBOX_CHECK_SOCKET` set to that path.
- Check scratch: `~/.arbox/checks/<session>/<id>/`, **created by the runner**
  and mounted into the arbox container **read-only** at the same path. The
  agent reads check outputs from there (the skill's promotion step copies
  them into its own output dir); only the check container can write it.

### What a request may choose

| Field | Constraint |
|---|---|
| `argv` | any; passed as a list, never through a shell |
| `scratch` id | `^[a-z0-9][a-z0-9_-]{0,63}$` (the skill's agent-id rule); the runner maps it to its own dir |
| `cwd` | absolute path without `.`/`..` inside the scratch dir or the workspace (default: the scratch dir); resolved inside the check container |
| `env` | names `^[A-Z_][A-Z0-9_]*$`, values free; nothing is copied from the host |
| limits | may lower, never raise, the session maxima |
| `browser` | bool, see [Browser mode](#browser-mode) |
| stdin | streamed — how the agent hands fixtures to a check, since it cannot write into check scratch |

### What a request can never choose

Image, network, mounts, user, capabilities, devices, security options, or any
other docker flag. The runner builds the `docker run` argument vector itself.

### `docker run` template

```
docker run --init --name arbox-check-<session>-<n>
  --label arbox.check.session=<session>
  --network none
  --read-only
  --cap-drop ALL --security-opt no-new-privileges
  --user <uid>:<gid>
  --memory <M> --memory-swap <M> --pids-limit <P> --cpus <C>
  --ulimit fsize=<F>
  --tmpfs /tmp:size=<T>
  --mount type=bind,src=<workspace>,dst=<workspace>,readonly
  --mount type=bind,src=<git common dir>,dst=…,readonly   # worktrees only
  --mount type=bind,src=~/.rustup,dst=…,readonly
  --mount type=bind,src=~/.cargo,dst=…,readonly
  --mount type=bind,src=<check scratch>,dst=<check scratch>
  --workdir <cwd>
  -e HOME=<scratch>/home -e LANG=C.UTF-8 -e CARGO_NET_OFFLINE=true
  -e CARGO_TARGET_DIR=<scratch>/target -e ARBOX_CHECK=1  [request env...]
  <session image tag> <argv...>
```

- No `--rm`: the runner waits, reads `State.OOMKilled` with `docker inspect`,
  then removes the container, so it can report OOM and timeout distinctly.
- `no-new-privileges` matters: the image gives the user passwordless sudo,
  and this flag makes the setuid `sudo` unable to elevate.
- Docker's default seccomp and AppArmor profiles apply unchanged.

### How the skill's controls are met

| Control | Mechanism |
|---|---|
| 1. No external network | `--network none` (own loopback only) |
| 2. Allowlisted env | only the image's `ENV` lines + runner defaults + request env |
| 3. Read-only target/toolchain | read-only bind mounts, `--read-only` root fs |
| 4. Scratch-only writes, no creds/sockets | only the check's scratch is writable; no state, Wayland, audio, or socket mounts exist in the check container |
| 5. Limits | `--memory`/`--memory-swap`, `--pids-limit`, `--cpus`, `--ulimit fsize`, capped `/tmp` tmpfs, runner-enforced wall clock (`docker kill`) |

Parallel hunters are fully apart: separate cgroups, PID namespaces, `/tmp`,
`/dev/shm`, loopback, and scratch. A runaway check cannot starve or OOM other
checks or the agent.

### Browser mode

`arbox-check run --browser ...`. The image already ships Playwright,
Chromium and Firefox under `/opt/ms-playwright`. Browser mode only changes the
limits: larger memory and pids defaults, `--shm-size 1g`. Each browser check
gets its own loopback for a dev server inside the same container, its own
`/dev/shm`, and a real per-check memory cap — no `prlimit --as` problem, since
the cap is a cgroup, not an address-space limit. Headless only.

---

## Threat model for the runner socket

The socket is new host access: anything in the arbox container can reach it
— the agent, and any target code the agent wrongly runs outside a check.
Check containers never see it.

**Worst case through a valid request:** start containers that have no
network, a read-only view of the workspace and toolchain the agent can
already read, write access only to a runner-created scratch dir, and
resources bounded by the session maxima × the parallel-check cap. That grants
nothing the agent does not already have.

**Symlink/TOCTOU on mount sources:** docker resolves bind-mount sources when
it starts the container, so any path the agent can write could be swapped for
a symlink (e.g. to `~`) between validation and mount. The design removes the
problem rather than validating around it:

- workspace, git common dir, `~/.rustup`, `~/.cargo` — fixed at session start;
  the arbox container cannot rename these mount points;
- scratch — created by the runner under `~/.arbox/checks/<session>/`, which
  the arbox container sees read-only, so the agent cannot plant symlinks;
- symlinks *inside* any mount resolve in the check container's own
  filesystem, where nothing else is mounted.

**Parsing:** the runner is Rust, caps request size (e.g. 1 MiB), rejects
unknown fields, and never invokes a shell.

**Resource abuse:** per-check maxima, parallel-check cap with a queue,
wall-clock kill.

**Cleanup:** every check container carries the session label. At session end
the runner `docker rm -f`s anything left. If `arbox` itself is killed,
`arbox clean` also removes labeled check containers.

---

## Implementation

### Commit 0 — ✅ docs: add plan for the check runner

This file, plus the superseded note on `PLAN-nested-sandbox.md`.

### Commit 1 — ✅ `--check-runner` + `arbox-check`

Follows the opt-in host-access pattern (`AudioAccess` / `SerialAccess`).

As built, where it differs from the bullets below:

- No `detect_*`: there is no host resource to probe, so `arbox status` uses
  `launch::check_runner_summary()`. `check_runner::prepare` plays the
  `require_*` role (Linux-only, binds the socket before the image build).
- The module is `src/check_runner.rs` (unix-only); the client's doc,
  `src/arbox-check.md`, holds the protocol and threat model.
- `TMPDIR` is not set: `/tmp` is the check's private 512 MiB tmpfs, which
  is capped, unlike scratch.
- `remove_tree` first makes every real directory writable, since a check can
  leave read-only directories that would stop `remove_dir_all`.
- An end-to-end test drives the real socket against a fake `docker` script.

- **`src/main.rs`** — `--check-runner` and `--keep-scratch-dirs` (both
  global; the latter `requires = "check_runner"`), plumbed into `Opts`.
- **`src/launch.rs`** — `CheckRunnerAccess` with `detect_check_runner`
  (pure), `require_check_runner` (Linux-only; bails before any image build on
  macOS/Windows), `apply(&mut Command)` (socket mount, read-only scratch-root
  mount, `ARBOX_CHECK_SOCKET`), `summary()`; the runner thread started in
  `run()` before `docker run`, cleanup after it returns: remove leftover
  check containers, then the session's scratch dir unless
  `--keep-scratch-dirs`. Scratch removal must not follow symlinks the checks
  planted (`std::fs::remove_dir_all` does not follow them).
- **Runner module** — request validation and a pure function that builds the
  check's `docker run` argument vector from a validated request. Module
  placement per the existing layout (`launch` orchestrates execution).
- **`src/arbox-check.py`** + `BUILD_FILES` entry + `COPY` in `src/Dockerfile`
  (after the browser layer, so it stays cached).
- **`src/image.rs`** — `arbox status` line, e.g.
  `check runner: off (--check-runner runs target code in per-check containers)`;
  `arbox clean` also removes labeled check containers.
- **Docs** — README security-model bullet + flag section + "How it works"
  step 6; SECURITY.md: anything a request can obtain beyond the template is
  in scope.
- **Tests (no Docker)** — exact check `docker run` args for representative
  requests; validation rejects bad ids, `..`/absolute `cwd`, bad env names,
  raised limits, unknown fields; exact arbox-container args with the flag;
  `--keep-scratch-dirs` without `--check-runner` is rejected; scratch
  cleanup removes a tree containing a symlink to an outside dir without
  touching the outside dir.
  Python tests for `arbox-check` framing in `tests/test_arbox_check.py`.

### Commit 2 — ✅ browser mode + security-audit recipe

- `--browser` limits and `--shm-size` in the template, with tests.
- README section: the security-audit recipe below, and a browser smoke test.

## Usage (after both commits)

```bash
mkdir -p ~/security-audit-skill
arbox --check-runner --rw ~/security-audit-skill claude
```

- The skill is installed at `~/.claude/skills/security-audit/`; Node for its
  validators is in the image.
- `--rw ~/security-audit-skill`: the skill's default output dir; not mounted
  by default, so a run would otherwise be lost on exit.

## Verification (developer-run; needs Docker)

- `arbox-check describe` lists all five controls.
- A check cannot reach `1.1.1.1`, can bind and connect on loopback.
- A check cannot see `~/.claude`, `~/.claude.json`, or the Wayland socket.
- A check cannot write the workspace or `~/.cargo`; can write its scratch.
- `sudo id` fails inside a check.
- A memory hog is reported as OOM-killed and does not affect the agent; a
  `sleep` past the timeout is reported as timed out.
- Two parallel checks cannot see each other's processes or scratch.
- `cargo test` of a crate already in the `~/.cargo` registry builds offline
  with read-only `~/.cargo` (cargo may need a writable `CARGO_HOME`; if so,
  a scratch `CARGO_HOME` that reads the read-only registry).
- Browser: headless Chromium and Firefox launch; `playwright test` against a
  loopback dev server passes.

## Known gaps

- **Disk** — scratch is a host directory, so only per-file size
  (`--ulimit fsize`) and the `/tmp` tmpfs are capped. A size-capped scratch
  would need a tmpfs volume plus runner-side copy-out; deferred.
- **Dependencies** — checks use only what is already present (the `~/.cargo`
  registry, an existing `node_modules`); the skill forbids fetching.
- **Startup** — about 0.5–1 s per check.

## Decisions

- ✅ Separate containers over nested sandboxes, chiefly because parallel
  hunters cannot interfere with each other or the agent.
- ✅ Linux-only, like `--gpu`.
- ✅ Runtime files under `~/.arbox/`.
- ✅ Browser support in scope.
- ✅ **Scratch retention**: `~/.arbox/checks/<session>/` is deleted at
  session end, after claude's container exits and every check container is
  gone. `--keep-scratch-dirs` keeps it for post-mortem debugging and prints
  its path on stderr at exit. If `arbox` is killed, cleanup does not run;
  `arbox clean` removes leftover scratch (kept or not) along with labeled
  check containers. Deleting is the default because scratch can hold
  gigabytes per hunter, is written by the code under audit (symlinks, crafted
  files), and cannot be promoted to evidence by a later session anyway.
- ✅ **Dependency**: `serde` + `serde_json` approved for the
  request/response format (the Python client has `json` built in).
- ✅ **Flag name**: `--check-runner`.
- ✅ **Defaults and maxima** — per check: memory 2g, pids 512, cpus 2,
  timeout 600 s, fsize 1g, `/tmp` 512m; browser: memory 4g, pids 2048,
  shm 1g; session maxima: memory 8g, pids 4096, timeout 3600 s; parallel
  checks: 4.

## Rejected alternatives

Measured 2026-10-03 on this host (Ubuntu noble, kernel 6.8, Docker 29.5.2,
`apparmor_restrict_unprivileged_userns=1`). Details in
[PLAN-nested-sandbox.md](PLAN-nested-sandbox.md).

- **`--network none` on arbox** — kills the agent's API access; fixes one of
  five controls.
- **Nested `bwrap` in the arbox container** — needs a relaxed seccomp profile
  *and* a custom AppArmor profile (`docker-default` has `deny mount,`;
  `apparmor=unconfined` breaks user namespaces on this host), installed once
  with sudo. Widens kernel attack surface (user namespaces + mounts); memory
  cap only container-wide.
- **Landlock + network namespace in the arbox container** — Landlock ABI 4
  works today with no changes (filesystem allowlist and TCP denial verified;
  UDP not covered, hence the network namespace, which needs the seccomp
  change). Cheaper, but: memory/CPU/process caps shared with the agent and
  other hunters, named unix sockets not blocked on kernel 6.8, process list
  visible.
- **Docker socket in the arbox container** — root on the host.
- **Egress-allowlist proxy** — keeps the agent online but does not sandbox
  target code; still useful later on its own.
