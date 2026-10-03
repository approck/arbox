# PLAN — `--nested-sandbox` and `arbox-jail`

> **Superseded by [PLAN-check-runner.md](PLAN-check-runner.md)** (2026-10-03):
> per-check containers instead of a sandbox nested in the arbox container.
> Kept for its measurements of seccomp and AppArmor behavior on this host,
> which explain why. The Landlock alternative is summarized in the new plan.

Goal: run Cloudflare's [security-audit skill](https://github.com/cloudflare/security-audit-skill)
in full-audit mode inside `arbox claude`, including the phases that execute
target code (reconnaissance build probes, hunting checks, candidate validation).

## Status legend
- ✅ done / verified
- ⬜ not started
- ❓ open question for the developer

---

## What the skill requires

The agent keeps its network (it needs the Anthropic API). Only
**target-controlled** processes — builds, tests, fixtures, fuzzers, browsers —
must run inside an OS-enforced sandbox with all of:

1. No external network; an isolated loopback namespace is allowed.
2. An empty environment populated from an explicit allowlist, with
   scratch-local `HOME`, temp dirs, and caches.
3. Target and toolchain read-only.
4. Writes only to the agent's assigned `scratch/`; no credentials, sockets,
   shared services, or host home exposed.
5. Low CPU, memory, process, file-size, disk, and wall-clock limits.

Without them the skill does not fail: it keeps the lead as `needs_validation`
and does a source-only audit. Plain `--network none` on arbox is the wrong
tool: it cuts the agent off from its API and fixes only control 1.

## Findings (measured 2026-10-03)

Inside the current arbox container:

| Control | arbox today | Fixable in-container now? |
|---|---|---|
| No external net | `--network host`; `unshare -n` → EPERM as user and as root | No |
| Empty allowlisted env | inherits everything | Yes (`env -i`) |
| Target/toolchain read-only | workspace and `~/.cargo` mounted rw | No (needs mount ns) |
| Scratch-only writes, no creds/sockets | `~/.claude/.credentials.json` readable, Wayland socket present | No (needs mount ns) |
| CPU/mem/proc/fsize limits | none (`memory.max` = max) | Partly (`prlimit`) |
| Disk limit | none | No |
| Wall-clock | — | Yes (`timeout`) |

- Root in the container has Docker's default caps (`CapEff a80425fb`, no
  `SYS_ADMIN`); `bwrap` is not in the image.
- Host has `kernel.apparmor_restrict_unprivileged_userns=1`.
- Host Docker Engine: **29.5.2**; host and image codename: `noble`.

Host tests (`ubuntu:noble`, `unshare -Urn true`):

| `docker run` options | Result |
|---|---|
| default | ❌ `unshare failed: Operation not permitted` |
| `--security-opt seccomp=unconfined` | ✅ works |
| `seccomp=unconfined` + `apparmor=unconfined` | ❌ `write failed /proc/self/uid_map` |

Conclusion: **seccomp is the only blocker.** AppArmor's `docker-default`
profile must stay on — without it the host's
`apparmor_restrict_unprivileged_userns` rule applies to the now-unconfined
process and strips its capabilities in the new namespace.

---

## Pending verification

### ⬜ bwrap as uid 1000 with only seccomp relaxed

Decides whether `arbox-jail` can use a PID namespace with a fresh `/proc`
(the kernel refuses a fresh procfs mount when the container's `/proc` has
masked paths, which Docker adds by default).

```bash
docker run --rm --security-opt seccomp=unconfined ubuntu:noble bash -c '
apt-get update -qq && apt-get install -y -qq bubblewrap >/dev/null 2>&1
as1000() { setpriv --reuid=1000 --regid=1000 --clear-groups "$@"; }
bwrap --version

echo "== 1. unshare as uid 1000"
as1000 unshare -Urn true && echo PASS

echo "== 2. bwrap, own PID namespace + fresh /proc"
as1000 bwrap --unshare-all --die-with-parent --ro-bind / / --proc /proc --dev /dev --tmpfs /tmp \
  sh -c "tail -n +3 /proc/net/dev | cut -d: -f1; echo PASS"

echo "== 3. bwrap fallback, no PID namespace, container /proc"
as1000 bwrap --unshare-user --unshare-net --unshare-ipc --unshare-uts --die-with-parent \
  --ro-bind / / --ro-bind /proc /proc --dev /dev --tmpfs /tmp \
  sh -c "tail -n +3 /proc/net/dev | cut -d: -f1; echo PASS"

echo "== 4. /dev/shm writable (Chromium needs it)"
as1000 bwrap --unshare-all --die-with-parent --ro-bind / / --proc /proc --dev /dev --tmpfs /tmp \
  sh -c "echo x > /dev/shm/t && echo PASS"
'
```

| Check | PASS means | FAIL means |
|---|---|---|
| 1 | non-root namespace creation works with only seccomp relaxed; Commit 1 holds | Commit 1 needs rework |
| 2 | `lo` only, and `arbox-jail` can use its own PID namespace | likely `Can't mount proc` (Docker's masked `/proc` paths); use check 3 |
| 3 | fallback works: controls 1–4 hold, target code sees the container's process list (not the host's) | no viable variant; plan needs rework |
| 4 | browser mode needs no extra `/dev/shm` setup | `arbox-jail --browser` mounts a tmpfs on `/dev/shm` |

Unmasking `/proc` (`--security-opt systempaths=unconfined`) is **not** a
fallback: it would expose `/proc/kcore`, `/proc/keys` etc. to the whole
container.

**Result (2026-10-03, bubblewrap 0.9.0):** check 1 ✅ PASS; checks 2–4 ❌
`bwrap: Failed to make / slave: Permission denied`.

### ⚠ Blocker: AppArmor `docker-default` denies mounts

`EACCES` (not `EPERM`) on bwrap's first mount call is an LSM denial. Docker's
`docker-default` profile (moby/profiles apparmor template, as vendored in
`docker-v29.5.2`) contains `deny mount,` and has no `pivot_root` rule, so no
mount namespace can be set up under it — user + network namespaces alone
(check 1) are fine. `apparmor=unconfined` is not an option on this host
(breaks user namespaces, see above).

Proposed fix, pending the test below: a custom AppArmor profile
`arbox-nested-sandbox` = `docker-default` with `deny mount,` replaced by
`mount,` + `pivot_root,` + `userns,`. It must be installed once on the host
with root (`/etc/apparmor.d/` + `apparmor_parser -r`), so Commit 1 grows a
host-install step modeled on `arbox install-nvidia-container-toolkit`.

### ⬜ Test: bwrap under a custom AppArmor profile

Load a temporary profile on the host, rerun checks 1–4 under it, then
remove it.

```bash
sudo tee /etc/apparmor.d/arbox-nested-test >/dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile arbox-nested-test flags=(attach_disconnected,mediate_deleted) {
  include <abstractions/base>
  network,
  deny network alg,
  capability,
  file,
  umount,
  mount,
  pivot_root,
  userns,
  signal (receive) peer=unconfined,
  signal (receive) peer=runc,
  signal (send,receive) peer=arbox-nested-test,
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/kcore rwklx,
  ptrace (trace,tracedby,read,readby) peer=arbox-nested-test,
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/arbox-nested-test
```

Then the same `docker run` block as above, with
`--security-opt apparmor=arbox-nested-test` added after
`--security-opt seccomp=unconfined`. Cleanup:

```bash
sudo apparmor_parser -R /etc/apparmor.d/arbox-nested-test
sudo rm /etc/apparmor.d/arbox-nested-test
```

The test profile is trimmed (it omits `docker-default`'s `/proc` and `/sys`
write denials); the real one keeps every `docker-default` rule except
`deny mount,`.

---

## Commit 1 — ⬜ `--nested-sandbox`

Opt-in flag that permits user/mount/net namespaces inside the container, so a
sandbox can be built in it. It jails nothing itself. Also makes Claude Code's
own bubblewrap-based `/sandbox` usable inside arbox.

**Security posture:** widens the kernel attack surface reachable from the
container (unprivileged user namespaces are a recurring source of kernel
LPEs). Off by default, per-invocation, documented as such.

- **`src/main.rs`** — `--nested-sandbox` bool on `Cli` (`global` like the
  other launch flags), plumbed into `Opts`. The misplaced-option warning picks
  it up from clap automatically.
- **`src/launch.rs`** — `Opts.nested_sandbox`; a pure function emitting the
  docker args so a test can assert them exactly; applied in `run()`.
- **Seccomp profile** — Docker's default profile with namespace creation
  allowed for non-`SYS_ADMIN` callers, instead of `seccomp=unconfined`
  (which would also re-enable `io_uring`, `keyctl`, etc.).
  - Source: `github.com/moby/profiles/seccomp` **v0.2.3**, the copy vendored
    in moby tag `docker-v29.5.2` (host Docker Engine 29.5.2) at
    `vendor/github.com/moby/profiles/seccomp/default.json`. Apache-2.0 →
    attribution in `NOTICE`.
  - Delta, checked against that file:
    - remove rules 18–19 (`clone` allowed only with namespace flags masked
      out, for non-`SYS_ADMIN`) and rule 20 (`clone3` → `ENOSYS` for
      non-`SYS_ADMIN`), since libseccomp rejects conflicting actions for one
      syscall;
    - add one unconditional allow rule for `clone`, `clone3`, `mount`,
      `umount2`, `unshare`, `setns`, `pivot_root`.
    - `pivot_root` is in no rule of the default profile at all (runc calls it
      before seccomp applies), and `bwrap` needs it.
    - Everything else in the `CAP_SYS_ADMIN` block (rule 17: `bpf`,
      `perf_event_open`, `fsopen`/`fsmount`, `syslog`, …) stays gated;
      `io_uring_*` and `keyctl` remain denied.
    - `sethostname` only if `arbox-jail` ever sets a hostname.
  - The docker CLI reads `--security-opt seccomp=<path>` client-side, so the
    profile is embedded in the binary and written under `~/.arbox/` before
    launch.
  - Upkeep: the embedded JSON must be refreshed when Docker's default
    profile changes.
- **Container-wide resource caps** — with the flag, also pass
  `--memory <N>` and `--pids-limit <N>`. This is the only real memory limit
  available: `prlimit --as` cannot be used for browsers or WebAssembly (see
  Commit 2), and an unprivileged container cannot create per-check cgroups.
  On overflow the OOM killer picks the largest process in the container —
  normally the target's browser or build, not claude. The cap covers the
  agent too and is not per-check; recorded as a known gap.
- **Platform**: Linux-only; `--nested-sandbox` on macOS/Windows is a hard
  error before any image build, as `--gpu` is.
- **`src/Dockerfile`** — `bubblewrap` in the **second** apt layer (browser
  layer stays cached). Changes the image hash → next launch rebuilds.
- **`src/image.rs`** — `arbox status` line, e.g.
  `nested sandbox: off (--nested-sandbox permits user namespaces)`.
- **Docs** — README security-model bullet + flag section + "How it works"
  step 6; SECURITY.md: namespace creation reaching the container without
  the flag is in scope.
- **Tests** — exact docker args with and without the flag, including the
  seccomp, `--memory`, and `--pids-limit` args.

## Commit 2 — ⬜ `arbox-jail`

`/usr/local/bin/arbox-jail`, baked into the image like `codex-wayland.py`
(and included in the image hash the same way). Runs one command under all of
the skill's controls, so per-check isolation does not depend on the agent
hand-writing a correct `bwrap` line.

Why a script and not a README recipe — two concrete leaks in the obvious
`bwrap --ro-bind / /`:

- `~/.claude/.credentials.json` is readable inside arbox, so target code could
  read it.
- A read-only mount does not stop `connect()` on a unix socket, so the Wayland
  and PulseAudio sockets stay usable.

So the script builds the filesystem view from an explicit allowlist instead
of exposing `/`:

- `--unshare-all` (or the fallback set above), `--die-with-parent`,
  `--new-session`, loopback only.
- `--clearenv` + allowlisted variables; `HOME`, `TMPDIR`, caches under scratch.
- `/usr`, `/lib*`, `/etc` essentials, toolchain (`~/.rustup`, `~/.cargo`)
  and the target read-only; scratch read-write; nothing else.
- `prlimit` (CPU time, address space, nproc, fsize) + `timeout`.
- Offline tooling defaults, e.g. `CARGO_NET_OFFLINE=true`.

### Browser mode: `arbox-jail --browser`

Needed to confirm the skill's client-side classes (`CLIENT-SIDE.md`: DOM
injection, postMessage trust, UI redress, prototype pollution); without a
browser those stay `needs_validation`. The skill allows "local
browser/emulator tests with dummy accounts" inside the sandbox. A mode of the
script, not a new arbox flag — the image already ships Playwright, Chromium
and Firefox.

| Need | How |
|---|---|
| Browser binaries | `--ro-bind /opt/ms-playwright`; `PLAYWRIGHT_BROWSERS_PATH` on the env allowlist |
| Node + Playwright | the global npm install, read-only |
| Shared memory | fresh `/dev` from `bwrap --dev` (verify `/dev/shm` works for Chromium) |
| Fonts | `/usr/share/fonts`, `/etc/fonts` read-only; fontconfig cache under scratch |
| Chromium's own sandbox | not needed — Playwright launches Chromium with `--no-sandbox` by default |
| Display | headless only; the Wayland socket stays out of the jail (the skill forbids exposing sockets) |
| Dev server for the test page | runs inside the jail on loopback; if it writes beside the source (e.g. `node_modules/.vite`), run from a throwaway copy in scratch, which the skill allows |

Limits differ from the default mode:

- **No `prlimit --as`** — V8 and Chromium's allocator reserve tens of GB of
  address space at startup, so any useful cap crashes them. Memory is bounded
  by the container-wide `--memory` from Commit 1 instead.
- **Generous `RLIMIT_NPROC`** (~512) — it counts every process and thread of
  uid 1000, claude's included, and Chromium spawns many.
- CPU time, file size and wall clock stay as in the default mode.

Verify after implementing:

- Headless Chromium and Firefox both launch under `arbox-jail --browser`.
- `playwright test` against a page served on loopback inside the jail passes.
- An external URL fails to resolve or connect.

Also in this commit: README section with the security-audit recipe, including
the browser smoke test.

---

## Usage (after both commits)

```bash
mkdir -p ~/security-audit-skill
arbox --nested-sandbox --rw ~/security-audit-skill claude
```

- The skill is already installed at `~/.claude/skills/security-audit/`.
- Node for its validators is already in the image.
- `--rw ~/security-audit-skill` is required: the skill's default output dir
  is `~/security-audit-skill/<repo>/run-N`, which is not mounted by default,
  so a run would be lost when the container exits.

## Known gaps after both commits

- **Memory** — no per-check cgroup cap. Default mode has `prlimit --as`
  (address space only); browser mode has only the container-wide `--memory`,
  which also covers the agent.
- **Process count** — `RLIMIT_NPROC` is per uid, so it counts the agent's own
  processes too; `--pids-limit` is container-wide.
- **Disk** — only a per-file cap (`RLIMIT_FSIZE`). A size-capped tmpfs
  scratch would vanish before the skill's promotion step can copy files out.
- **Dependencies** — target code can use only what is already present (the
  `~/.cargo` registry, an existing `node_modules`); the skill forbids fetching.

## Decisions

- ✅ **Linux-only**, like `--gpu`: errors out immediately on macOS/Windows,
  before any image build.
- ✅ **Seccomp profile location**: written under `~/.arbox/` on the host.
- ✅ **Browser support**: in scope, as `arbox-jail --browser`.

## Open questions

- ❓ Container-wide cap defaults: proposed `--memory 8g`, `--pids-limit 4096`.
- ❓ How to override them: a value on the flag, or separate flags (e.g.
  `--sandbox-memory`)?

## Rejected alternatives

- **`--network none` on arbox** — kills the agent's API access; fixes one of
  five controls.
- **Egress-allowlist proxy** — keeps the agent online but does not sandbox
  target code; still useful later on its own.
- **Per-check sibling containers** — strongest isolation (cgroup limits), but
  needs the docker socket (root on the host) or a new host-side runner.
- **`seccomp=unconfined`** — simpler, but re-enables far more than namespaces.
- **`apparmor=unconfined`** — breaks user namespaces on this host (see tests).
