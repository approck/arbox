# PLAN — services inside a check: run a web app with its database under `--check-runner`

Goal: let one check run a real web application together with the database it
needs and a browser, all on the check's own loopback, so the
[security-audit skill](https://github.com/cloudflare/security-audit-skill)
can validate leads that need a running app. The motivating case is an
approck project (`myapp`): start it in a check and take a Chromium screenshot
of `/auth/`.

Extends [PLAN-check-runner.md](PLAN-check-runner.md). Nothing in that plan's
`docker run` template is relaxed: `--network none` stays, and a request still
cannot choose a mount.

## Status legend
- ✅ done / verified
- ⬜ not started
- ❓ open question for the developer

---

## Where it fails today

Observed 2026-11-13 (Ubuntu noble host, the image built from `src/Dockerfile`
at `f11303e`). The usual way to start the project is:

```bash
approck asset sync
approck service start
approck service status
approck db reload -p myapp
approck run -p myapp
```

| Step | In a check | Why |
|---|---|---|
| `approck asset sync` | no | downloads; a check has no network |
| `approck service start` / `status` | no | service definitions carry Docker settings (read from text in approck's `arsrv` helper binary, not from running it ❓ confirm); neither a session nor a check has Docker |
| `approck db reload -p myapp` | no | needs the database service |
| `approck run -p myapp` | no | fails with `deno 2.7.1 is not downloaded`: the asset store `~/.local/share/approck` is not mounted in a check, and `HOME` is `<scratch>/home` |

Two more facts:

- The image carries database **clients** only (`postgresql-client`,
  `redis-tools`, `default-mysql-client`). No server binary exists in it.
- The asset store is 189 MB and holds `deno 2.7.1`, `uv 0.11.2`, and
  `mold 2.40.4`. A session that mounts it read-only can use it: approck
  verified those three by hash without writing to the store.
- The session container already gets the store read-only by default
  (`launch::mount_specs`). Checks do not.

## What the skill allows

From the skill's "Universal execution safety":

- "no external network; use only an isolated loopback namespace when the
  check needs local client/server traffic";
- no credentials, sockets, **shared services**, or host home exposed to
  target code;
- no installing or fetching dependencies;
- dummy principals, fixtures, and secrets only.

So the database has to run **inside the check**, reached over `127.0.0.1`,
loaded with fixture data. Reaching a database on the host, or one in another
container, is out.

## Design

```
check container (one `arbox-check run --browser`)   --network none
├── postgres / redis      data in <scratch>, listen on 127.0.0.1
├── the app               reads its tools from a read-only host dir
└── chromium (headless)   http://127.0.0.1:<port>/...
```

Three parts. A and B are arbox changes; C is documentation.

### Part A — `--check-ro PATH`: host-chosen read-only mounts for checks

A check can use only what is mounted in it: the workspace, an out-of-tree git
common dir, `~/.rustup`, `~/.cargo`. Tools that keep downloaded runtimes
elsewhere (approck's asset store) are invisible. `--check-ro` lets the
**host user** add directories, fixed when the session starts.

- `arbox --check-runner --check-ro ~/.local/share/approck claude`.
  Repeatable, global, `requires = "check_runner"`.
- Resolved before the image build: canonicalized like `--ro`, must be an
  existing directory, otherwise a hard error.
- Mounted read-only at the same path in **every** check of the session, by
  appending to `Target::read_only`. `docker_run_args`, `describe`, and
  `verify`'s read-only probe already iterate that list.
- It does not mount anything into the session container. Session `--ro` /
  `--rw` mounts stay separate and do not flow into checks.
- A request still cannot name a mount. The wire format is unchanged.

A path is refused when it:

1. contains a comma (the existing `--mount` rule);
2. lies **inside** a directory the session can write (the workspace,
   `~/.cargo`, a state mount, any `--rw` path). The session could rename it
   and leave a symlink, and Docker resolves bind sources when the check
   starts. A path *equal* to a session mount is fine: the session cannot
   rename its own mount point;
3. is `/`, the home directory, or an ancestor of it;
4. is, contains, or lies inside a credential or state path arbox knows: the
   agent state dirs, the wrangler and gh config dirs, `~/.gitconfig`,
   `~/.ssh`, `~/.arbox`.

Finding the tools: a check has `HOME=<scratch>/home`, so a tool that looks
under `$HOME` will not see the mounted path. The request points it there
with the existing `--env`, for approck
`--env XDG_DATA_HOME=/home/<you>/.local/share` (❓ confirm approck resolves
its store through `XDG_DATA_HOME`; the binary names the variable).

### Part B — database servers in the image

- Add the servers to apt part 2 (below the browser layer, which stays
  cached): `postgresql` and `redis-server`. MariaDB only if a project needs
  it. Unversioned package names, since the image follows the host's Ubuntu
  codename.
- Stop Debian's post-install from creating a system-wide cluster during the
  build: install `postgresql-common` first, set
  `create_main_cluster = false` in
  `/etc/postgresql-common/createcluster.conf` with `sed`, then install the
  rest. This is the order the official `postgres` image uses.
- Debian keeps `initdb`, `pg_ctl`, and `postgres` in
  `/usr/lib/postgresql/<major>/bin`, off `PATH`. Link them into
  `/usr/local/bin` at build time with a glob, so no major version is
  hard-coded.
- Nothing is started by the image. The binaries are inert until a check (or
  a session) runs them.
- Inside a check they run as the session uid with no capabilities, which
  both servers support: `initdb -D <scratch>/pgdata`, sockets in `/tmp`,
  `listen_addresses=127.0.0.1`.
- The embedded Dockerfile hash changes, so the next launch rebuilds the
  image.

### Part C — one check that starts everything (README recipe)

Sketch, not yet run. Ports and credentials must match the project's config:

```bash
arbox-check run --scratch myapp --browser --cwd "$PWD" \
  --env XDG_DATA_HOME="$HOME/.local/share" -- sh -c '
  S=$(dirname "$HOME")                          # the scratch dir
  if [ ! -d "$S/pgdata.clean" ]; then           # first call for this scratch id
    initdb -D "$S/pgdata" >/dev/null
    pg_ctl -D "$S/pgdata" -o "-c listen_addresses=127.0.0.1 -k /tmp" -w start
    approck db reload -p myapp                   # fixtures only
    pg_ctl -D "$S/pgdata" -w stop
    mv "$S/pgdata" "$S/pgdata.clean"
  fi
  rm -rf "$S/pgdata" && cp -a "$S/pgdata.clean" "$S/pgdata"
  pg_ctl -D "$S/pgdata" -o "-c listen_addresses=127.0.0.1 -k /tmp" -w start
  approck run -p myapp >"$HOME/server.log" 2>&1 &
  for _ in $(seq 120); do
    curl -s -o /dev/null http://127.0.0.1:3032/ && break; sleep 0.5
  done
  playwright screenshot --browser chromium http://127.0.0.1:3032/auth/ "$HOME/auth.png"'
```

What each call costs:

| | Every call | Once per scratch id |
|---|---|---|
| Start database and web server | yes | |
| Load the database | | yes; later calls copy `pgdata.clean` |
| Build the app | | yes; `CARGO_TARGET_DIR` is in scratch |

- No process survives a call, so servers always restart.
- One call may run many tests: start everything once, then take every
  screenshot the check needs.
- Each audit agent has its own scratch id and cannot see the others, so each
  one that needs the app loads its own database once.
- Ports never collide: every check has its own loopback, and nothing outside
  the check can connect to it. Results leave as files in scratch.

### What approck has to provide (outside this repo)

- `approck run` and `approck db reload` must work against services that
  `approck service start` did not start. ❓ unknown; this is the gate below.
- `approck db reload` must load fixtures, not real data.
- The asset store must be complete on the host before the session:
  `approck asset sync` there. Seen from a session on 2026-11-13, `arcli
  0.1.0` and `arsrv 0.1.0` were reported missing from the store.

### How the skill's controls stay met

| Control | Change |
|---|---|
| 1. No external network | none; `--network none` |
| 2. Allowlisted env | none; `XDG_DATA_HOME` arrives as a request `--env` |
| 3. Read-only target/toolchain | the new mounts are read-only too |
| 4. Scratch-only writes, no creds/sockets/shared services | services are per check, in scratch; rules 3 and 4 above keep credentials out; `verify` scans the new mounts for sockets |
| 5. Limits | servers share the check's cgroup, pids, and wall clock |

---

## Threat model changes

- **New mount sources.** `--check-ro` paths join the workspace and toolchain
  as bind sources. They are chosen on the host command line, canonicalized
  once, and refused when the session could rename them (rule 2), so the
  symlink-swap argument of PLAN-check-runner still holds.
- **What target code can read grows** by exactly the directories the host
  user named. Rules 3 and 4 stop the obvious mistakes; `verify`'s secrets
  probe still fails if a credential path shows up in a check.
- **Sockets inside a `--check-ro` dir** are reachable from a check, like
  sockets inside the workspace. `verify` scans every read-only mount for
  socket files (bounded depth) instead of skipping them.
- **A `--check-ro` dir the session can also write** (the same path given to
  `--rw`) lets the session change what a check executes. That is no gain:
  the session already chooses every check's command.
- **Database servers** add no host access. They run unprivileged inside the
  check and listen only on its loopback.

---

## Implementation

### Commit 0 — ⬜ docs: add plan for services inside a check

This file.

### Gate — ✅ answered by one run in a check and by reading approck

2026-11-13. The host test was not needed in the end.

**The run.** With the image from Commits 1 and 2,
`--check-ro ~/.local/share/approck`, and `XDG_DATA_HOME` set by the request,
`approck run -p myapp` built approck's CLI from the monorepo, offline, in
2m 05s, then stopped:

```
Socket not found: /var/run/docker.sock
service(s) postgres-17, redis-7, rustfs-1 are not accepting connections
and the Docker daemon is unreachable to start them
```

**What approck does**, read from its source:

- Service checks are probe-first: PostgreSQL by logging in with the
  service's role, Redis by `PING`, the object store by a TCP connect. Docker
  is used only when a probe fails, so services already listening in the
  check satisfy it. There is no switch to run without Docker.
- The app needs PostgreSQL 17 with pgvector (its schema uses `halfvec`, so
  pgvector 0.7 or newer), Redis started with a high `--databases`, and
  RustFS over HTTPS.
- The object store and the app are reached by name, under a wildcard
  development domain that public DNS resolves to 127.0.0.1, with a
  certificate for that domain. The app answers only TLS under its own name.
- `approck run` and `approck db reload` write into the checkout (generated
  sources, a generated-files directory, `node_modules`), run `deno install`,
  and start the binary from `<checkout>/target`, ignoring
  `CARGO_TARGET_DIR`. The reload's post-load scripts need the network.

**What follows:**

- ✅ Services inside the check are the right shape.
- A check has to resolve names to its own loopback: Commit 3.
- The image needs PostgreSQL 17 with a current pgvector, and RustFS:
  Commit 4.
- `approck run` cannot drive a read-only checkout. Two ways on:
  1. **Run what the host already built.** Load the generated SQL with
     `psql`, start the app binary from `target/` with its generated config,
     open it in Chromium. No approck, no build, no deno. ✅ Worked on
     2026-11-13: Chromium rendered the app's login page inside a check, over
     TLS under the app's own name. One image on the page did not load.
  2. **Build inside the check.** Copy the checkout into scratch and run
     approck there. It needs a populated deno cache and a build that fits
     the limits (the per-file cap is 1 GiB). ⬜ not attempted.
- The generated config carries whatever keys the developer's local settings
  hold. A check has no network, but the session can read its output: an
  audit should run with dummy keys.

### Commit 1 — ✅ `--check-ro`

As built, where it differs from the bullets below:

- `arbox status` does not list resolved paths: it has no launch to resolve
  them against. Its `checks:` line names the flag, and every launch prints
  the resolved dirs on stderr (`arbox: read-only in every check: ...`).
- Rule 4 refuses; it does not warn.
- `check_runner::mountable` holds the comma rule, shared by the runner and
  `launch::require_check_ro`, so a bad path fails before the image build.
- A `--check-ro` dir a check already has (the workspace, `~/.cargo`) is not
  mounted twice.

- **`src/main.rs`** — `--check-ro <PATH>` (repeatable, global,
  `requires = "check_runner"`), plumbed into `Opts`.
- **`src/launch.rs`** — a pure function that resolves the paths and applies
  the four refusal rules against the session's mount list, called before the
  image build; `start_check_runner` appends the result to
  `Target::read_only`. No `detect_*` (nothing to probe) and no `apply` on the
  session command (the session gets nothing).
- **`src/check_runner.rs`** — no template change; the existing comma check
  already covers `Target::read_only`.
- **`src/arbox-check.py`** — `verify` scans read-only mounts for sockets.
- **`src/image.rs`** — `arbox status` lists the resolved `--check-ro` paths.
- **Docs** — README security-model bullet and a flag section under Sandboxed
  checks; SECURITY.md scope line; the template and threat model in
  `src/arbox-check.md`.
- **Tests (no Docker)** — exact check `docker run` args with one extra
  mount; each refusal rule; `--check-ro` without `--check-runner` is
  rejected; `describe` lists the extra mount; the socket scan finds a socket
  in a read-only mount.

### Commit 2 — ✅ database servers in the image

Written and tested command by command in a running arbox container (noble,
2026-11-13); the image build itself has not been run. In that container:

- the install order above left `pg_lsclusters` empty and started nothing;
- `initdb`, `pg_ctl start`, a `psql` query, and `pg_ctl stop` worked as uid
  1000 with `HOME` elsewhere (PostgreSQL 16.15, unix socket only);
- `redis-server` answered `PING` on a unix socket (Redis 7.0.15);
- a fresh data directory is 39 MB.

- **`src/Dockerfile`** — packages in apt part 2, the `createcluster.conf`
  line, the `/usr/local/bin` links, and the comment block above the layer.
- **Docs** — README "How it works" step 4 and the "Another service" bullet
  under Checking the browser.

### Commit 3 — ✅ `--host NAME`: names for the check's own loopback

A check has no DNS, so a server that must be reached by name does not
resolve. A request may now carry `hosts`; the runner adds
`--add-host NAME:127.0.0.1` for each.

- Request-level, unlike `--check-ro`: the names are the project's, and the
  address is fixed by the runner, so there is nothing for the host user to
  approve. A name is dot-separated labels of lowercase letters, digits, and
  inner hyphens; at most 32 per check.
- **`src/check_runner.rs`** — `hosts` in the wire request and the validated
  request, `valid_host_name`, the template lines, tests for the exact
  arguments and each refusal.
- **`src/arbox-check.py`** — `run --host NAME`, the `describe` line, and a
  `verify` check that a requested name resolves to `127.0.0.1`.
- **Docs** — the client, protocol, template, and threat model in
  `src/arbox-check.md`; README; SECURITY.md; the request table in
  PLAN-check-runner.md.
- Not verified: that Docker accepts `--add-host` together with
  `--network none`. `arbox-check verify` shows it.

### Commit 4 — ✅ PostgreSQL 17 with pgvector, and RustFS, in the image

Supersedes Commit 2's choice of Ubuntu's own PostgreSQL. Tested command by
command in a running arbox container (noble, 2026-11-13); the image build
itself has not been run.

- **PostgreSQL** comes from apt.postgresql.org at `PG_MAJOR` (17), enabled
  with the script and signing key Ubuntu ships in `postgresql-common`. On an
  Ubuntu release that repository does not carry, the build falls back to
  Ubuntu's PostgreSQL without pgvector instead of failing. In the test:
  PostgreSQL 17.12 and pgvector 0.8.7, no cluster created, nothing started,
  and an approck app's generated SQL (16 schemas, 126 tables) loaded in
  under a second as the service's role.
- **RustFS** 1.0.5 is a pinned download checked against the release's
  SHA-256, a 292 MB static binary. In the test: the install step as plain
  shell commands, a wrong checksum stopping it, and the server starting
  unprivileged and answering HTTPS under its development name.
- **Docs** — the Dockerfile comments, the pin table in AGENTS.md, README.

### Fix — ✅ `verify` no longer fails on the scratch mount's own parents

Every check has `~/.arbox` in it, because its scratch is mounted below that
path. The secrets probe counted the directory's existence as a leak, so
`verify` failed on every host. It now passes when `~/.arbox` holds nothing
but the directories down to the checks root, and still fails on anything
else there (profiles, runner sockets, another session's root).

### Commit 5 — ⬜ README recipe: a web app with a database in one check

Part C, rewritten around "run what the host already built", once the first
screenshot has worked.

## Verification (developer-run; needs Docker)

- `arbox --check-runner --check-ro ~/.local/share/approck run arbox-check verify --browser`
  passes, including the new read-only and socket probes.
- A `--check-ro` path inside the workspace, inside `~/.cargo`, equal to
  `~`, or equal to `~/.claude` is refused before the image build.
- In a check: `initdb`, start PostgreSQL on `127.0.0.1`, `psql` connects;
  `redis-server` starts and `redis-cli ping` answers.
- A second check running at the same time cannot connect to the first one's
  database.
- The Part C command writes `auth.png` showing the `/auth/` page; a second
  call skips the load and finishes faster.

## Known gaps

- **`approck service start` stays unusable in a check.** Services are
  started by hand or by a script, so their versions and settings can drift
  from approck's own definitions.
- **Server versions**: PostgreSQL is fixed at `PG_MAJOR` and floats within
  it; Redis follows the Ubuntu release; RustFS is pinned.
- **Image size** grows by the 292 MB RustFS binary and the PostgreSQL
  packages.
- **Start-up per call**: servers and the app restart in every call. Batch
  the work; revisit if the gate's numbers are too high.
- **Disk**: a database in scratch is capped per file only, as before.

## Decisions

- ✅ Services run inside the check, on its loopback: the only shape that
  matches the skill's wording.
- ✅ Session `--ro` mounts are not inherited by checks. A session mount may
  hold data that target code must not read; checks get an explicit flag.
- ✅ Flag name: `--check-ro`.
- ✅ Rule 4: refuse credential paths. A warning is easy to miss, and the
  cost of a miss is a credential in front of untrusted code.
- ✅ Servers in the image: PostgreSQL 17 with pgvector, Redis, and RustFS:
  what an approck app's service definitions name.
- ✅ Host names are chosen by the request; the address never is.
- ❓ Who owns the non-Docker start-up: an approck feature, or a per-project
  script next to the recipe.

## Rejected alternatives

- **Docker socket in a check** — root on the host; already rejected in
  PLAN-check-runner.
- **A check that reaches the host's database** — an external network path
  and a shared service; the skill forbids both.
- **Runner-managed service containers on an internal Docker network** — not
  a loopback-only namespace; images and mounts would come from workspace
  config the runner must not trust; much more runner code and new `verify`
  probes.
- **Piping the asset store in on stdin** (`tar` into `$HOME/.local/share`)
  — needs no arbox change and works as a stopgap, but copies 189 MB per
  scratch id in every session.
- **A long-lived check that later calls run commands in** — would start
  services once per session; a new runner feature with shared state between
  commands. Deferred until the gate's timings show batching is not enough.
