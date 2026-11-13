# Check runner (`--check-runner`, `arbox-check`)

`arbox --check-runner <verb>` lets the session run target code — builds,
tests, fixtures, browsers — in throwaway **sibling** containers instead of in
the session container itself. The host side is `src/check_runner.rs`; the
client is `src/arbox-check.py`, installed in the image as
`/usr/local/bin/arbox-check`. `src/dockerfile.rs` embeds the client next to
the Dockerfile, so it is part of the image hash and build context; the
Dockerfile copies it below the downloaded agents, so client edits rebuild
nothing else.

## Shape

The host `arbox` process already stays alive for the whole session (it waits
on `docker run`). With the flag it also:

1. creates `~/.arbox/run/<session>/runner.sock` and
   `~/.arbox/checks/<session>/` (both mode 0700) and listens on the socket —
   before the image build, so a failure costs nothing;
2. bind-mounts the socket into the session at `/run/arbox/runner.sock`
   (`ARBOX_CHECK_SOCKET`), and the checks root **read-only** at its own path
   (`ARBOX_CHECK_SCRATCH_ROOT`);
3. serves requests on a background thread until `docker run` returns, then
   removes the session's check containers, the run dir, and the checks root
   (kept with `--keep-scratch-dirs`).

`<session>` is `<pid>-<hex>`. `arbox clean` removes containers and dirs whose
pid is no longer running — what a killed session leaves behind — and leaves
live sessions alone.

`--check-ro PATH` (repeatable) adds a host directory to every check of the
session, read-only at its own path. `launch::require_check_ro` resolves the
paths before the image build and hands them to the runner in
`Target::read_only`, next to the toolchain. The session container gets
nothing from the flag, and no request can name a mount.

## Client

```
arbox-check run --scratch ID [--cwd DIR] [--env NAME=VALUE]... [--host NAME]...
                [--browser] [--memory-mb N] [--pids N] [--cpus N]
                [--timeout SECONDS] -- CMD [ARGS...]
arbox-check describe
```

`run` streams the check's stdout and stderr, forwards stdin when it is not a
terminal, and exits with the check's exit status. Outcomes that are not the
command's own get fixed statuses and a note on stderr: 124 timed out, 137 out
of memory, 125 the runner refused or failed the request. Ctrl+C closes the
socket, which makes the runner kill the check. `describe` prints the sandbox
in the terms the security-audit skill asks about.

The scratch id names `<checks root>/<id>/`. Checks with the same id share it,
so a hunter's build cache survives between its own checks; different ids
never see each other's. The session sees every scratch dir read-only — that
is how the agent reads a check's output — but only checks can write there. To
hand a check input files, pipe them in on stdin.

## Protocol

One connection per request. Every message is a frame: one kind byte, a
big-endian `u32` length, then that many bytes. Frames over 1 MiB are
refused.

| Kind | Direction | Payload |
|---|---|---|
| `Q` | client → runner | the JSON request; always first |
| `I` | client → runner | stdin bytes |
| `Z` | client → runner | end of stdin |
| `O` / `E` | runner → client | stdout / stderr bytes |
| `X` | runner → client | JSON result (last frame) |
| `F` | runner → client | JSON `{"error": ...}` (last frame) |

Request fields: `op` (`run` or `describe`); for `run`, `argv` (non-empty),
`scratch` (`^[a-z0-9][a-z0-9_-]{0,63}$`), and optionally `cwd` (absolute,
no `.`/`..`, inside the workspace or the check's scratch), `env` (object;
names `^[A-Z_][A-Z0-9_]*$`), `hosts` (at most 32 lowercase DNS names),
`memory_mb`, `pids`, `cpus`, `timeout_secs`, `browser` (bool).
Unknown fields are rejected. The result carries `exit_code`, `timed_out`,
`oom_killed`, and the `limits` the check ran under. Closing the connection
before the result kills the check.

## The check container

Built from a fixed template (`docker_run_args`); a request only fills the
command, working directory, extra env, and limits:

- `--network none` (a private loopback only), `--read-only` root, a private
  512 MiB `/tmp`;
- `--add-host NAME:127.0.0.1` for each name in the request's `hosts`. A
  check has no DNS, and a dev server that must be reached by name (the host
  name its TLS certificate carries) would otherwise not resolve. The address
  is always the check's own loopback; the request supplies only names;
- `--cap-drop ALL` and `no-new-privileges`, which also stops the image's
  passwordless sudo from elevating;
- the session uid:gid;
- the workspace, an out-of-tree git common dir, `~/.rustup`, `~/.cargo`, and
  any `--check-ro` dir read-only; the check's scratch dir read-write; nothing
  else — no agent
  state, credentials, `~/.gitconfig`, Wayland or audio socket, devices, or
  runner socket;
- env: the image's defaults plus `HOME=<scratch>/home`, `LANG`,
  `CARGO_NET_OFFLINE=true`, `CARGO_TARGET_DIR=<scratch>/target`,
  `ARBOX_CHECK=1`, and the request's `env`;
- `--memory` with equal `--memory-swap`, `--pids-limit`, `--cpus`,
  `--ulimit fsize` (1 GiB), and a wall-clock timeout the runner enforces
  with `docker kill`.

| | Default | Maximum |
|---|---|---|
| memory | 2048 MiB | 8192 MiB |
| processes | 512 | 4096 |
| CPUs | 2 (or the host's count, if lower) | the host's core count |
| time | 600 s | 3600 s |

At most four checks run at once; further requests wait for a slot.

## Browser checks

`--browser` (`"browser": true`) is the same template with larger defaults —
4096 MiB and 2048 processes, since Chromium and Firefox spawn many processes
and threads — plus `--shm-size 1g`: Docker's 64 MB `/dev/shm` default crashes
Chromium on any non-trivial page. Explicit limits still override the
defaults, within the same maxima. The image already carries Playwright with
Chromium and Firefox under `PLAYWRIGHT_BROWSERS_PATH`, so nothing is
downloaded. Browsers run headless: no display socket reaches a check. A dev
server the test starts listens on the check's own loopback, so the page under
test, the browser, and the server all live and die with that one container,
and its memory cap is a cgroup limit that covers all three.

## Verify

`arbox-check verify [--browser]` tests the sandbox on this host rather than
trusting the template: Docker version, kernel, cgroup setup and AppArmor all
vary. It uses only the normal request path, so it tests what an audit gets:

1. `describe`, which also returns the uid/gid and `env_names` — the image's
   `ENV` names (`docker image inspect`), the runner-set names (`runner_env`,
   shared with the template), and `HOSTNAME`;
2. in the session: the checks root refuses writes with `EROFS`;
3. a check running `arbox-check probe <expectations>` — an internal
   subcommand, run from the image's own copy of this client, that inspects
   the container from inside (network, mounts, scratch, secrets, sockets,
   devices, env, capabilities, `no_new_privs`, seccomp, AppArmor, uid, sudo,
   cgroup limits, `RLIMIT_FSIZE`, PID namespace) and prints JSON;
4. checks that trip the limits: `sleep 30` under `--timeout 2` must be
   reported timed out, 256 MiB under `--memory-mb 64` OOM-killed, and fewer
   than 200 threads may start under `--pids 32`; and a check asking for the
   host `arbox-verify.test` must resolve it to `127.0.0.1`;
5. with `--browser`: the probe again in a `--browser` check (adding a
   `/dev/shm` size check), and both browsers screenshotting a page served on
   the check's loopback.

Each result is `PASS`, `FAIL`, or `SKIP` (the probe cannot apply on this
host). Exit status: 0 with no failures, 1 otherwise, 125 without a runner.

## Threat model

The socket is new host access: anything in the session container can use
it. A valid request can only start a container that has no network, sees the
workspace and toolchain read-only (which the session already reads), writes
only a scratch dir the runner created, and is bounded by the maxima and the
parallel cap. That grants nothing the session does not already have.

Docker resolves bind-mount sources when the container starts, so any mount
source the session could write would be open to a symlink swap between
validation and mount. None is: the workspace, git dir, and toolchain paths
are fixed when the session starts, and scratch dirs are created by the runner
under a root the session sees read-only. A symlink a check plants inside its
scratch resolves in the check's own filesystem, where nothing else is
mounted. The runner creates `<scratch>/home` without following an existing
entry, and removes scratch without following links. Mount sources containing
a comma are refused, since a comma would end the `--mount` value early.

`--check-ro` dirs are further mount sources, so the same rule decides which
are allowed. The host user names them on the command line and they are
canonicalized once, before the session exists. One that lies inside a
directory the session can write (the workspace, `~/.cargo`, a state mount, a
`--rw` path) is refused: the session could rename it and leave a symlink in
its place. A path equal to a session mount is fine, since a container cannot
rename its own mount point. The home directory, anything containing it, and
every credential or agent-state path arbox knows (`launch::credential_paths`)
are refused as well, because target code reads whatever is mounted. That list
cannot know every secret on a host; what a `--check-ro` dir exposes is the
host user's decision.

A socket file inside the workspace or another read-only mount is reachable
from a check: a read-only mount does not stop `connect()`. git's fsmonitor
daemon, for one, keeps `.git/fsmonitor--daemon.ipc` there, leading to a host
process. `verify` searches every read-only mount and reports any it finds.

A request's `hosts` reach docker as `--add-host` values, the one place a
request string lands inside a docker flag's value rather than in its own
argument. The runner writes the address itself, always `127.0.0.1`, and
accepts a name only if it is dot-separated labels of lowercase letters,
digits, and inner hyphens, so a name cannot carry a colon and an address of
its own. The worst a request can do is make a name resolve to the loopback of
a container that has no other network.

The runner never runs a shell, caps frame size, and reports errors only to
the client: it runs while the session's TUI owns the terminal.

Not covered: disk use in scratch is bounded only per file (`RLIMIT_FSIZE`);
a check can use only dependencies already present (the `~/.cargo` registry,
an existing `node_modules`).
