//! Host side of `--check-runner`. The host `arbox` process already outlives
//! the session container (it blocks on `docker run`), so it also serves a unix
//! socket through which the container can run one command in a fresh,
//! locked-down sibling container: a "check". Every check gets the same fixed
//! `docker run` template; a request picks only the command, a scratch id, a
//! working directory, extra env vars, and limits no higher than the session
//! maxima. Protocol, client, and threat model: `src/arbox-check.md`.

use anyhow::{anyhow, bail, Context, Result};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Component, Path, PathBuf};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Docker label carrying the session id on every check container, so a
/// crashed session's leftovers can be found again (`arbox clean`).
const SESSION_LABEL: &str = "arbox.check.session";

// Frame kinds. Client to runner: request, stdin data, stdin end. Runner to
// client: stdout, stderr, result, error.
const FRAME_REQUEST: u8 = b'Q';
const FRAME_STDIN: u8 = b'I';
const FRAME_STDIN_END: u8 = b'Z';
const FRAME_STDOUT: u8 = b'O';
const FRAME_STDERR: u8 = b'E';
const FRAME_RESULT: u8 = b'X';
const FRAME_ERROR: u8 = b'F';

/// Largest frame either side accepts. Bounds what a client can make the
/// runner allocate.
const MAX_FRAME: u32 = 1 << 20;
const PUMP_CHUNK: usize = 64 * 1024;

/// Checks that may run at once; later requests queue for a slot.
const PARALLEL: usize = 4;
/// Per-file size cap (`RLIMIT_FSIZE`) inside every check.
const FSIZE_BYTES: u64 = 1 << 30;
/// Size of each check's private `/tmp`.
const TMP_SIZE: &str = "512m";

/// The resource limits one check runs under.
#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
pub struct Limits {
    pub memory_mb: u64,
    pub pids: u64,
    pub cpus: f64,
    pub timeout_secs: u64,
}

/// What a check gets when its request names no limits.
const DEFAULT_LIMITS: Limits = Limits {
    memory_mb: 2048,
    pids: 512,
    cpus: 2.0,
    timeout_secs: 600,
};

/// Defaults for `--browser` checks: Chromium and Firefox need more memory,
/// and spawn many processes and threads.
const BROWSER_LIMITS: Limits = Limits {
    memory_mb: 4096,
    pids: 2048,
    ..DEFAULT_LIMITS
};
/// `/dev/shm` for browser checks. Docker's 64 MB default crashes Chromium on
/// any non-trivial page.
const BROWSER_SHM_SIZE: &str = "1g";

/// The most a request may ask for. CPUs are capped by the host's core count
/// instead (`Session::max_cpus`).
const MAX_MEMORY_MB: u64 = 8192;
const MAX_PIDS: u64 = 4096;
const MAX_TIMEOUT_SECS: u64 = 3600;
/// Host names one request may map to the check's loopback.
const MAX_HOSTS: usize = 32;

/// What the session container side of the runner needs to know about where
/// things live. Fixed for the session; no request can change any of it.
pub struct Target {
    /// The session's image, which every check also runs.
    pub tag: String,
    pub uid: u32,
    pub gid: u32,
    /// The git workspace, mounted read-only in every check.
    pub workspace: PathBuf,
    /// Further read-only mounts: an out-of-tree git common dir, the host's
    /// `~/.rustup` and `~/.cargo`, and the `--check-ro` dirs.
    pub read_only: Vec<PathBuf>,
}

struct Session {
    id: String,
    target: Target,
    scratch_root: PathBuf,
    max_cpus: f64,
    /// The docker CLI. Tests substitute a fake.
    docker: PathBuf,
}

impl Session {
    fn defaults(&self, browser: bool) -> Limits {
        let base = if browser {
            BROWSER_LIMITS
        } else {
            DEFAULT_LIMITS
        };
        Limits {
            cpus: base.cpus.min(self.max_cpus),
            ..base
        }
    }

    fn maxima(&self) -> Limits {
        Limits {
            memory_mb: MAX_MEMORY_MB,
            pids: MAX_PIDS,
            cpus: self.max_cpus,
            timeout_secs: MAX_TIMEOUT_SECS,
        }
    }

    fn scratch(&self, id: &str) -> PathBuf {
        self.scratch_root.join(id)
    }
}

/// A validated `run` request.
#[derive(Debug, PartialEq)]
struct CheckRequest {
    argv: Vec<String>,
    scratch_id: String,
    cwd: PathBuf,
    env: BTreeMap<String, String>,
    /// Names that resolve to the check's own loopback.
    hosts: BTreeSet<String>,
    limits: Limits,
    browser: bool,
}

#[derive(Debug, PartialEq)]
enum Op {
    Run(CheckRequest),
    Describe,
}

/// The request as it arrives on the wire. Unknown fields are rejected, so a
/// client cannot believe it set something the runner ignores.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WireRequest {
    op: String,
    #[serde(default)]
    argv: Vec<String>,
    scratch: Option<String>,
    cwd: Option<PathBuf>,
    #[serde(default)]
    env: BTreeMap<String, String>,
    #[serde(default)]
    hosts: Vec<String>,
    memory_mb: Option<u64>,
    pids: Option<u64>,
    cpus: Option<f64>,
    timeout_secs: Option<u64>,
    #[serde(default)]
    browser: bool,
}

#[derive(Serialize)]
struct CheckResult {
    /// `None` when the docker CLI itself died from a signal.
    exit_code: Option<i32>,
    timed_out: bool,
    oom_killed: bool,
    limits: Limits,
}

#[derive(Serialize)]
struct Description<'a> {
    uid: u32,
    gid: u32,
    /// Every env var name a check may carry when its request adds none.
    env_names: Vec<String>,
    workspace: &'a Path,
    read_only: &'a [PathBuf],
    scratch_root: &'a Path,
    network: &'static str,
    defaults: Limits,
    browser_defaults: Limits,
    browser_shm_size: &'static str,
    maxima: Limits,
    parallel: usize,
    fsize_bytes: u64,
    tmp_size: &'static str,
}

fn parse_request(body: &[u8], s: &Session) -> Result<Op> {
    let wire: WireRequest = serde_json::from_slice(body).context("malformed check request")?;
    match wire.op.as_str() {
        "describe" => Ok(Op::Describe),
        "run" => validate(wire, s).map(Op::Run),
        other => bail!("unknown op {other:?}"),
    }
}

fn validate(w: WireRequest, s: &Session) -> Result<CheckRequest> {
    if w.argv.first().is_none_or(|a| a.is_empty()) {
        bail!("argv must name a command");
    }
    if w.argv.iter().any(|a| a.contains('\0')) {
        bail!("argv must not contain NUL bytes");
    }
    let scratch_id = w.scratch.context("a scratch id is required")?;
    if !valid_scratch_id(&scratch_id) {
        bail!("scratch id {scratch_id:?} must match ^[a-z0-9][a-z0-9_-]{{0,63}}$");
    }
    let scratch = s.scratch(&scratch_id);
    let cwd = match w.cwd {
        None => scratch,
        Some(cwd) => {
            if !cwd.is_absolute()
                || cwd
                    .components()
                    .any(|c| matches!(c, Component::ParentDir | Component::CurDir))
            {
                bail!(
                    "cwd {} must be an absolute path without . or ..",
                    cwd.display()
                );
            }
            if !cwd.starts_with(&s.target.workspace) && !cwd.starts_with(&scratch) {
                bail!(
                    "cwd {} must be inside the workspace {} or the check's scratch {}",
                    cwd.display(),
                    s.target.workspace.display(),
                    scratch.display()
                );
            }
            cwd
        }
    };
    for (name, value) in &w.env {
        if !valid_env_name(name) {
            bail!("env name {name:?} must match ^[A-Z_][A-Z0-9_]*$");
        }
        if value.contains('\0') {
            bail!("env {name} must not contain NUL bytes");
        }
    }
    if w.hosts.len() > MAX_HOSTS {
        bail!("at most {MAX_HOSTS} hosts per check");
    }
    if let Some(bad) = w.hosts.iter().find(|h| !valid_host_name(h)) {
        bail!("host {bad:?} must be a lowercase DNS name: letters, digits, hyphens, dots");
    }
    let (d, m) = (s.defaults(w.browser), s.maxima());
    let limits = Limits {
        memory_mb: within("memory_mb", w.memory_mb, d.memory_mb, m.memory_mb)?,
        pids: within("pids", w.pids, d.pids, m.pids)?,
        cpus: match w.cpus {
            None => d.cpus,
            Some(x) if x.is_nan() || x <= 0.0 => bail!("cpus must be positive"),
            Some(x) if x > m.cpus => bail!("cpus {x} exceeds the session maximum {}", m.cpus),
            Some(x) => x,
        },
        timeout_secs: within(
            "timeout_secs",
            w.timeout_secs,
            d.timeout_secs,
            m.timeout_secs,
        )?,
    };
    Ok(CheckRequest {
        argv: w.argv,
        scratch_id,
        cwd,
        env: w.env,
        hosts: w.hosts.into_iter().collect(),
        limits,
        browser: w.browser,
    })
}

fn within(name: &str, value: Option<u64>, default: u64, max: u64) -> Result<u64> {
    match value {
        None => Ok(default),
        Some(0) => bail!("{name} must be positive"),
        Some(v) if v > max => bail!("{name} {v} exceeds the session maximum {max}"),
        Some(v) => Ok(v),
    }
}

/// A lowercase DNS name: dot-separated labels of letters, digits, and inner
/// hyphens. Strict because the name is written into an `--add-host` value,
/// where a colon would start the address.
fn valid_host_name(name: &str) -> bool {
    name.len() <= 253
        && name.split('.').all(|label| {
            (1..=63).contains(&label.len())
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        })
}

/// Whether `p` can be a `--mount` source. A comma would end the `--mount`
/// value early and let the rest of the path be read as mount options.
pub fn mountable(p: &Path) -> bool {
    p.to_str().is_some_and(|s| !s.contains(','))
}

/// The security-audit skill's agent-id rule. Lowercase only, so two ids can
/// never name the same directory on a case-insensitive filesystem.
fn valid_scratch_id(id: &str) -> bool {
    let mut bytes = id.bytes();
    bytes
        .next()
        .is_some_and(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
        && id.len() <= 64
        && bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
}

fn valid_env_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    bytes
        .next()
        .is_some_and(|b| b.is_ascii_uppercase() || b == b'_')
        && bytes.all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
}

/// The complete `docker run` argument list for one check. This is the
/// contract: nothing in a request reaches docker except through the
/// `--workdir`, `-e`, limit, and command slots below.
fn docker_run_args(s: &Session, name: &str, req: &CheckRequest) -> Vec<String> {
    let t = &s.target;
    let scratch = s.scratch(&req.scratch_id);
    let bind = |p: &Path, read_only: bool| {
        let ro = if read_only { ",readonly" } else { "" };
        format!("type=bind,src={0},dst={0}{ro}", p.display())
    };
    let mut args: Vec<String> = Vec::new();
    let mut push = |items: &[&str]| args.extend(items.iter().map(|i| i.to_string()));
    // No `--rm`: the runner reads `State.OOMKilled` after exit, then removes
    // the container itself.
    push(&["run", "-i", "--init", "--name", name]);
    push(&["--label", &format!("{SESSION_LABEL}={}", s.id)]);
    push(&["--network", "none", "--read-only"]);
    // A check has no DNS. A server reached by name, as a TLS certificate's
    // host name requires, needs that name in /etc/hosts. The address is
    // always the check's own loopback; a request picks only the names.
    for host in &req.hosts {
        push(&["--add-host", &format!("{host}:127.0.0.1")]);
    }
    // `no-new-privileges` also neuters the image's passwordless sudo: a
    // setuid binary cannot raise privileges under it.
    push(&["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]);
    push(&["--user", &format!("{}:{}", t.uid, t.gid)]);
    let l = req.limits;
    let memory = format!("{}m", l.memory_mb);
    // Swap equal to memory means no swap at all, so the cap is real.
    push(&["--memory", &memory, "--memory-swap", &memory]);
    push(&[
        "--pids-limit",
        &l.pids.to_string(),
        "--cpus",
        &l.cpus.to_string(),
    ]);
    push(&["--ulimit", &format!("fsize={FSIZE_BYTES}")]);
    push(&["--tmpfs", &format!("/tmp:rw,nosuid,nodev,size={TMP_SIZE}")]);
    if req.browser {
        push(&["--shm-size", BROWSER_SHM_SIZE]);
    }
    push(&["--mount", &bind(&t.workspace, true)]);
    for p in &t.read_only {
        push(&["--mount", &bind(p, true)]);
    }
    push(&["--mount", &bind(&scratch, false)]);
    push(&["--workdir", &req.cwd.display().to_string()]);
    for (k, v) in runner_env(&scratch) {
        push(&["-e", &format!("{k}={v}")]);
    }
    for (k, v) in &req.env {
        push(&["-e", &format!("{k}={v}")]);
    }
    push(&[&t.tag]);
    args.extend(req.argv.iter().cloned());
    args
}

/// The env the runner sets in every check, on top of the image's `ENV`. One
/// list for the template and for `describe`, so `arbox-check verify` checks
/// against what checks really get.
fn runner_env(scratch: &Path) -> [(&'static str, String); 5] {
    let scratch = scratch.display();
    [
        ("HOME", format!("{scratch}/home")),
        ("LANG", "C.UTF-8".to_string()),
        ("CARGO_NET_OFFLINE", "true".to_string()),
        ("CARGO_TARGET_DIR", format!("{scratch}/target")),
        ("ARBOX_CHECK", "1".to_string()),
    ]
}

/// The names of the image's `ENV` entries, as Docker will set them in every
/// check.
fn image_env_names(docker: &Path, tag: &str) -> Result<Vec<String>> {
    let out = Command::new(docker)
        .args(["image", "inspect", "--format", "{{json .Config.Env}}", tag])
        .output()
        .context("running `docker image inspect`")?;
    if !out.status.success() {
        bail!(
            "`docker image inspect {tag}` failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        );
    }
    let env: Vec<String> = serde_json::from_slice(&out.stdout)
        .with_context(|| format!("parsing the env of image {tag}"))?;
    Ok(env
        .iter()
        .map(|kv| {
            kv.split_once('=')
                .map_or(kv.as_str(), |(k, _)| k)
                .to_string()
        })
        .collect())
}

fn describe(s: &Session) -> Result<Description<'_>> {
    let mut env_names = image_env_names(&s.docker, &s.target.tag)?;
    env_names.extend(runner_env(&s.scratch_root).map(|(k, _)| k.to_string()));
    // Docker sets HOSTNAME in every container.
    env_names.push("HOSTNAME".to_string());
    env_names.sort();
    env_names.dedup();
    Ok(Description {
        uid: s.target.uid,
        gid: s.target.gid,
        env_names,
        workspace: &s.target.workspace,
        read_only: &s.target.read_only,
        scratch_root: &s.scratch_root,
        network: "none (own loopback only)",
        defaults: s.defaults(false),
        browser_defaults: s.defaults(true),
        browser_shm_size: BROWSER_SHM_SIZE,
        maxima: s.maxima(),
        parallel: PARALLEL,
        fsize_bytes: FSIZE_BYTES,
        tmp_size: TMP_SIZE,
    })
}

fn write_frame(w: &mut impl Write, kind: u8, payload: &[u8]) -> io::Result<()> {
    let len = u32::try_from(payload.len())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "frame too large"))?;
    let mut header = [kind, 0, 0, 0, 0];
    header[1..].copy_from_slice(&len.to_be_bytes());
    w.write_all(&header)?;
    w.write_all(payload)?;
    w.flush()
}

/// `None` on a clean end of stream, before or inside a frame header.
fn read_frame(r: &mut impl Read) -> io::Result<Option<(u8, Vec<u8>)>> {
    let mut header = [0u8; 5];
    match r.read_exact(&mut header) {
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        other => other?,
    }
    let len = u32::from_be_bytes([header[1], header[2], header[3], header[4]]);
    if len > MAX_FRAME {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("frame of {len} bytes exceeds the {MAX_FRAME}-byte limit"),
        ));
    }
    let len = usize::try_from(len).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    let mut payload = vec![0u8; len];
    r.read_exact(&mut payload)?;
    Ok(Some((header[0], payload)))
}

/// The write half of a connection, shared by the stdout/stderr pumps and the
/// final reply so frames never interleave.
#[derive(Clone)]
struct FrameWriter(Arc<Mutex<UnixStream>>);

impl FrameWriter {
    fn send(&self, kind: u8, payload: &[u8]) -> io::Result<()> {
        write_frame(&mut *lock(&self.0), kind, payload)
    }
}

/// A poisoned lock only means another connection's thread panicked; the
/// state behind it is still consistent for these uses.
fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|p| p.into_inner())
}

struct SlotState {
    active: usize,
    closed: bool,
}

/// The parallel-check cap, plus the "session is ending" switch that turns
/// away anyone still queued.
struct Slots {
    state: Mutex<SlotState>,
    changed: Condvar,
}

struct Slot<'a>(&'a Slots);

impl Slots {
    fn new() -> Self {
        Slots {
            state: Mutex::new(SlotState {
                active: 0,
                closed: false,
            }),
            changed: Condvar::new(),
        }
    }

    fn acquire(&self) -> Result<Slot<'_>> {
        let mut st = lock(&self.state);
        while !st.closed && st.active >= PARALLEL {
            st = self.changed.wait(st).unwrap_or_else(|p| p.into_inner());
        }
        if st.closed {
            bail!("the arbox session is ending");
        }
        st.active += 1;
        Ok(Slot(self))
    }

    fn close(&self) {
        lock(&self.state).closed = true;
        self.changed.notify_all();
    }

    /// Wait for running checks to finish removing their containers, up to
    /// `timeout`.
    fn wait_idle(&self, timeout: Duration) {
        let deadline = Instant::now() + timeout;
        let mut st = lock(&self.state);
        while st.active > 0 {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                return;
            };
            st = self
                .changed
                .wait_timeout(st, left)
                .unwrap_or_else(|p| p.into_inner())
                .0;
        }
    }
}

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        lock(&self.0.state).active -= 1;
        self.0.changed.notify_all();
    }
}

/// One check container, removed when this goes out of scope whatever
/// happened to it.
struct Container<'a> {
    docker: &'a Path,
    name: String,
}

impl Container<'_> {
    fn docker_quiet(&self, args: &[&str]) -> Option<std::process::Output> {
        // Best effort: the container may already be gone, and the outcome is
        // read from `docker run`'s own exit status, not from these calls.
        Command::new(self.docker)
            .args(args)
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
            .ok()
    }

    fn kill(&self) {
        self.docker_quiet(&["kill", &self.name]);
    }

    fn oom_killed(&self) -> bool {
        // An unreadable state reports "not OOM": the exit code still tells
        // the client the check failed.
        self.docker_quiet(&["inspect", "--format", "{{.State.OOMKilled}}", &self.name])
            .is_some_and(|o| String::from_utf8_lossy(&o.stdout).trim() == "true")
    }
}

impl Drop for Container<'_> {
    fn drop(&mut self) {
        self.docker_quiet(&["rm", "-f", &self.name]);
    }
}

struct Shared {
    session: Session,
    slots: Slots,
    seq: AtomicU64,
    stopping: AtomicBool,
}

/// The runner's socket and directories, created before the image build so a
/// failure there costs nothing.
pub struct Prepared {
    listener: UnixListener,
    id: String,
    run_dir: PathBuf,
    socket: PathBuf,
    scratch_root: PathBuf,
    keep_scratch: bool,
    docker: PathBuf,
}

/// Create this session's runtime dir (holding the socket) and scratch root,
/// both mode 0700, and start listening.
pub fn prepare(home: &Path, keep_scratch: bool) -> Result<Prepared> {
    if !cfg!(target_os = "linux") {
        bail!("--check-runner is Linux-only");
    }
    let id = new_session_id();
    let arbox = home.join(".arbox");
    let run_dir = arbox.join("run").join(&id);
    let scratch_root = arbox.join("checks").join(&id);
    for dir in [&run_dir, &scratch_root] {
        if let Some(parent) = dir.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(dir)
            .with_context(|| format!("creating {}", dir.display()))?;
    }
    let socket = run_dir.join("runner.sock");
    let listener = UnixListener::bind(&socket)
        .with_context(|| format!("--check-runner: listening on {}", socket.display()))?;
    Ok(Prepared {
        listener,
        id,
        run_dir,
        socket,
        scratch_root,
        keep_scratch,
        docker: PathBuf::from("docker"),
    })
}

impl Prepared {
    pub fn socket(&self) -> &Path {
        &self.socket
    }

    pub fn scratch_root(&self) -> &Path {
        &self.scratch_root
    }

    /// Start serving requests in the background.
    pub fn start(self, target: Target) -> Result<Running> {
        let mounts = [&target.workspace, &self.scratch_root]
            .into_iter()
            .chain(&target.read_only);
        for p in mounts {
            if !mountable(p) {
                bail!(
                    "--check-runner: cannot mount {} (not UTF-8, or contains a comma)",
                    p.display()
                );
            }
        }
        let shared = Arc::new(Shared {
            session: Session {
                id: self.id,
                target,
                scratch_root: self.scratch_root.clone(),
                max_cpus: host_cpus(),
                docker: self.docker,
            },
            slots: Slots::new(),
            seq: AtomicU64::new(0),
            stopping: AtomicBool::new(false),
        });
        let accept = {
            let shared = Arc::clone(&shared);
            let listener = self.listener;
            thread::spawn(move || accept_loop(listener, shared))
        };
        Ok(Running {
            shared,
            accept: Some(accept),
            run_dir: self.run_dir,
            socket: self.socket,
            scratch_root: self.scratch_root,
            keep_scratch: self.keep_scratch,
        })
    }
}

/// A serving runner. Dropping it ends the session's checks and removes the
/// runtime dir, plus the scratch root unless `--keep-scratch-dirs`.
pub struct Running {
    shared: Arc<Shared>,
    accept: Option<JoinHandle<()>>,
    run_dir: PathBuf,
    socket: PathBuf,
    scratch_root: PathBuf,
    keep_scratch: bool,
}

impl Running {
    fn shutdown(&mut self) -> Result<()> {
        let s = &self.shared;
        s.stopping.store(true, Ordering::SeqCst);
        s.slots.close();
        // The accept loop checks `stopping` after each connection; this one
        // only exists to wake it. Failure means it is already gone.
        let _ = UnixStream::connect(&self.socket);
        if let Some(accept) = self.accept.take() {
            let _ = accept.join();
        }
        // Checks also kill their own containers once they see `stopping`; this
        // catches any that are still starting. A failure here must not skip
        // the dir cleanup below, so it is reported last.
        let containers = remove_containers(&s.session.docker, Some(&s.session.id));
        s.slots.wait_idle(Duration::from_secs(10));
        remove_tree(&self.run_dir)?;
        if self.keep_scratch {
            eprintln!(
                "arbox: check scratch kept at {}",
                self.scratch_root.display()
            );
        } else {
            remove_tree(&self.scratch_root)?;
        }
        containers.map(|_| ())
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        if let Err(e) = self.shutdown() {
            eprintln!("arbox: warning: check runner cleanup: {e:#} (`arbox clean` retries it)");
        }
    }
}

fn accept_loop(listener: UnixListener, shared: Arc<Shared>) {
    for conn in listener.incoming() {
        if shared.stopping.load(Ordering::SeqCst) {
            return;
        }
        let Ok(conn) = conn else {
            // A failed accept affects only the client that was connecting.
            // The pause keeps a persistent failure (out of fds) from spinning.
            thread::sleep(Duration::from_millis(100));
            continue;
        };
        let shared = Arc::clone(&shared);
        thread::spawn(move || serve(conn, &shared));
    }
}

/// Handle one connection. Errors go back to the client as an error frame:
/// this runs while the session's TUI owns the terminal, so nothing may print.
fn serve(conn: UnixStream, shared: &Shared) {
    let Ok(mut reader) = conn.try_clone() else {
        return;
    };
    let out = FrameWriter(Arc::new(Mutex::new(conn)));
    let reply = match read_frame(&mut reader) {
        Ok(Some((FRAME_REQUEST, body))) => match parse_request(&body, &shared.session) {
            Ok(Op::Describe) => describe(&shared.session)
                .and_then(|d| serde_json::to_vec(&d).map_err(anyhow::Error::from)),
            Ok(Op::Run(req)) => run_check(shared, req, reader, &out)
                .and_then(|r| serde_json::to_vec(&r).map_err(anyhow::Error::from)),
            Err(e) => Err(e),
        },
        Ok(Some((kind, _))) => Err(anyhow!(
            "expected a request frame, got {:?}",
            char::from(kind)
        )),
        Ok(None) | Err(_) => return,
    };
    let (kind, body) = match reply {
        Ok(body) => (FRAME_RESULT, body),
        Err(e) => (
            FRAME_ERROR,
            serde_json::json!({ "error": format!("{e:#}") })
                .to_string()
                .into_bytes(),
        ),
    };
    // If the client is gone there is no one left to tell.
    let _ = out.send(kind, &body);
}

fn run_check(
    shared: &Shared,
    req: CheckRequest,
    reader: UnixStream,
    out: &FrameWriter,
) -> Result<CheckResult> {
    let s = &shared.session;
    // Declared before the container so it is released after the container
    // is removed, which is what `Slots::wait_idle` waits for.
    let _slot = shared.slots.acquire()?;
    let scratch = s.scratch(&req.scratch_id);
    for dir in [scratch.clone(), scratch.join("home")] {
        create_dir_once(&dir)?;
    }
    let n = shared.seq.fetch_add(1, Ordering::SeqCst);
    let container = Container {
        docker: &s.docker,
        name: format!("arbox-check-{}-{n}", s.id),
    };
    let mut child = Command::new(&s.docker)
        .args(docker_run_args(s, &container.name, &req))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .context("starting `docker run` for a check")?;
    let pumps = [
        pump(child.stdout.take(), FRAME_STDOUT, out.clone()),
        pump(child.stderr.take(), FRAME_STDERR, out.clone()),
    ];
    let client_gone = Arc::new(AtomicBool::new(false));
    {
        let stdin = child.stdin.take();
        let gone = Arc::clone(&client_gone);
        thread::spawn(move || feed_stdin(reader, stdin, &gone));
    }
    let deadline = Instant::now() + Duration::from_secs(req.limits.timeout_secs);
    let mut timed_out = false;
    let mut killed = false;
    let status = loop {
        if let Some(status) = child.try_wait().context("waiting for a check")? {
            break status;
        }
        if !killed {
            let abandoned =
                client_gone.load(Ordering::SeqCst) || shared.stopping.load(Ordering::SeqCst);
            if abandoned || Instant::now() >= deadline {
                timed_out = !abandoned;
                container.kill();
                killed = true;
            }
        }
        thread::sleep(Duration::from_millis(100));
    };
    for p in pumps {
        let _ = p.join();
    }
    Ok(CheckResult {
        exit_code: status.code(),
        timed_out,
        oom_killed: container.oom_killed(),
        limits: req.limits,
    })
}

/// `mkdir` that tolerates an existing entry but never follows or replaces
/// one: a previous check may have left anything at that path, and the runner
/// must not write through it.
fn create_dir_once(dir: &Path) -> Result<()> {
    match std::fs::DirBuilder::new().mode(0o700).create(dir) {
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        other => other.with_context(|| format!("creating {}", dir.display())),
    }
}

/// Copy one output stream of `docker run` to the client as frames. Keeps
/// draining after the client is gone, so the container never blocks on a
/// full pipe.
fn pump(src: Option<impl Read + Send + 'static>, kind: u8, out: FrameWriter) -> JoinHandle<()> {
    thread::spawn(move || {
        let Some(mut src) = src else { return };
        let mut buf = vec![0u8; PUMP_CHUNK];
        loop {
            match src.read(&mut buf) {
                Ok(0) | Err(_) => return,
                Ok(n) => {
                    let _ = out.send(kind, &buf[..n]);
                }
            }
        }
    })
}

/// Copy the client's stdin frames into `docker run`. Anything other than
/// stdin data or its end marker, including the client hanging up, means the
/// client is gone, which the check loop answers by killing the container.
fn feed_stdin(mut reader: UnixStream, mut stdin: Option<ChildStdin>, gone: &AtomicBool) {
    loop {
        match read_frame(&mut reader) {
            Ok(Some((FRAME_STDIN, data))) => {
                if stdin.as_mut().is_some_and(|w| w.write_all(&data).is_err()) {
                    stdin = None;
                }
            }
            // Dropping the pipe closes the container's stdin.
            Ok(Some((FRAME_STDIN_END, _))) => stdin = None,
            _ => {
                gone.store(true, Ordering::SeqCst);
                return;
            }
        }
    }
}

fn new_session_id() -> String {
    // A clock before the epoch only costs uniqueness against an earlier
    // session that had the same pid.
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    format!("{}-{nanos:08x}", std::process::id())
}

/// Whether the arbox process that owns session `id` is still running. An id
/// that doesn't parse counts as live, so cleanup never removes what it
/// doesn't understand.
fn session_alive(id: &str) -> bool {
    let Some(pid) = id
        .split_once('-')
        .and_then(|(pid, _)| pid.parse::<libc::pid_t>().ok())
    else {
        return true;
    };
    if unsafe { libc::kill(pid, 0) } == 0 {
        return true;
    }
    io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

fn host_cpus() -> f64 {
    // Without a core count, cap at the default so requests still get it.
    std::thread::available_parallelism()
        .ok()
        .and_then(|n| u32::try_from(n.get()).ok())
        .map(f64::from)
        .unwrap_or(DEFAULT_LIMITS.cpus)
}

/// Remove check containers: one session's (`Some(id)`), or every session
/// whose arbox process is gone (`None`). Returns how many were removed.
fn remove_containers(docker: &Path, session: Option<&str>) -> Result<usize> {
    let filter = match session {
        Some(id) => format!("label={SESSION_LABEL}={id}"),
        None => format!("label={SESSION_LABEL}"),
    };
    let listing = Command::new(docker)
        .args(["ps", "-a", "--filter", &filter, "--format"])
        .arg(format!("{{{{.ID}}}} {{{{.Label \"{SESSION_LABEL}\"}}}}"))
        .output()
        .context("running `docker ps` to find check containers")?;
    if !listing.status.success() {
        bail!(
            "`docker ps` failed: {}",
            String::from_utf8_lossy(&listing.stderr).trim()
        );
    }
    let stdout = String::from_utf8_lossy(&listing.stdout);
    let ids: Vec<&str> = stdout
        .lines()
        .filter_map(|l| l.split_once(' '))
        .filter(|(_, owner)| session.is_some() || !session_alive(owner))
        .map(|(id, _)| id)
        .collect();
    if ids.is_empty() {
        return Ok(0);
    }
    let status = Command::new(docker)
        .args(["rm", "-f"])
        .args(&ids)
        .stdout(Stdio::null())
        .status()
        .context("running `docker rm -f` on check containers")?;
    if !status.success() {
        bail!("`docker rm -f` on check containers failed with {status}");
    }
    Ok(ids.len())
}

/// `remove_dir_all`, after making every real directory in the tree writable:
/// a check can leave read-only directories behind, which would otherwise
/// stop the removal. Symlinks are never followed, here or by
/// `remove_dir_all`, so a link a check planted cannot redirect either step.
fn remove_tree(root: &Path) -> Result<()> {
    fn make_writable(dir: &Path) -> io::Result<()> {
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
        for entry in std::fs::read_dir(dir)? {
            let entry = entry?;
            if entry.file_type()?.is_dir() {
                make_writable(&entry.path())?;
            }
        }
        Ok(())
    }
    match std::fs::symlink_metadata(root) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e).with_context(|| format!("inspecting {}", root.display())),
        Ok(m) if m.is_dir() => {
            make_writable(root).with_context(|| format!("unlocking {}", root.display()))?
        }
        Ok(_) => {}
    }
    std::fs::remove_dir_all(root).with_context(|| format!("removing {}", root.display()))
}

/// `arbox clean`: remove check containers and runner dirs left behind by
/// sessions whose arbox process is gone (killed before it could clean up).
/// Live sessions are left alone.
pub fn clean_stale(home: &Path) -> Result<()> {
    let removed = remove_containers(Path::new("docker"), None)?;
    if removed > 0 {
        eprintln!("[arbox] removed {removed} leftover check container(s)");
    }
    for sub in ["run", "checks"] {
        let dir = home.join(".arbox").join(sub);
        let entries = match std::fs::read_dir(&dir) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            other => other.with_context(|| format!("reading {}", dir.display()))?,
        };
        for entry in entries {
            let entry = entry.with_context(|| format!("reading {}", dir.display()))?;
            if entry
                .file_name()
                .to_str()
                .is_some_and(|n| !session_alive(n))
            {
                remove_tree(&entry.path())?;
                eprintln!("[arbox] removed {}", entry.path().display());
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn session() -> Session {
        Session {
            id: "4242-0000beef".to_string(),
            target: Target {
                tag: "arbox:nix-noble-uid1000-0123abcd".to_string(),
                uid: 1000,
                gid: 1000,
                workspace: PathBuf::from("/home/jason/code/app"),
                read_only: vec![
                    PathBuf::from("/home/jason/.rustup"),
                    PathBuf::from("/home/jason/.cargo"),
                ],
            },
            scratch_root: PathBuf::from("/home/jason/.arbox/checks/4242-0000beef"),
            max_cpus: 8.0,
            docker: PathBuf::from("docker"),
        }
    }

    fn run_op(json: &str) -> Result<CheckRequest> {
        match parse_request(json.as_bytes(), &session())? {
            Op::Run(req) => Ok(req),
            Op::Describe => panic!("not a run request: {json}"),
        }
    }

    #[test]
    fn minimal_request_gets_defaults_and_scratch_cwd() {
        let req = run_op(r#"{"op":"run","argv":["cargo","test"],"scratch":"h1"}"#).unwrap();
        assert_eq!(
            req,
            CheckRequest {
                argv: vec!["cargo".to_string(), "test".to_string()],
                scratch_id: "h1".to_string(),
                cwd: PathBuf::from("/home/jason/.arbox/checks/4242-0000beef/h1"),
                env: BTreeMap::new(),
                hosts: BTreeSet::new(),
                limits: DEFAULT_LIMITS,
                browser: false,
            }
        );
        assert_eq!(
            parse_request(br#"{"op":"describe"}"#, &session()).unwrap(),
            Op::Describe
        );
    }

    #[test]
    fn requests_outside_the_contract_are_rejected() {
        for (json, why) in [
            (r#"{"op":"run","argv":[],"scratch":"h1"}"#, "argv"),
            (r#"{"op":"run","argv":[""],"scratch":"h1"}"#, "argv"),
            (r#"{"op":"run","argv":["a\u0000b"],"scratch":"h1"}"#, "NUL"),
            (r#"{"op":"run","argv":["ls"]}"#, "scratch id is required"),
            (r#"{"op":"run","argv":["ls"],"scratch":"H1"}"#, "must match"),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"../x"}"#,
                "must match",
            ),
            (r#"{"op":"run","argv":["ls"],"scratch":"-x"}"#, "must match"),
            (r#"{"op":"run","argv":["ls"],"scratch":""}"#, "must match"),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cwd":"relative"}"#,
                "absolute",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cwd":"/home/jason/code/app/../.."}"#,
                "without . or ..",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cwd":"/home/jason"}"#,
                "must be inside",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cwd":"/home/jason/.arbox/checks/4242-0000beef/h2"}"#,
                "must be inside",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","env":{"path":"x"}}"#,
                "env name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","hosts":["a:10.0.0.1"]}"#,
                "lowercase DNS name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","hosts":["App.test"]}"#,
                "lowercase DNS name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","hosts":["-a.test"]}"#,
                "lowercase DNS name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","hosts":["a..test"]}"#,
                "lowercase DNS name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","hosts":[""]}"#,
                "lowercase DNS name",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","memory_mb":8193}"#,
                "exceeds",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","pids":0}"#,
                "positive",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cpus":9}"#,
                "exceeds",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","cpus":0}"#,
                "positive",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","timeout_secs":3601}"#,
                "exceeds",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","image":"alpine"}"#,
                "unknown field",
            ),
            (
                r#"{"op":"run","argv":["ls"],"scratch":"h1","network":"host"}"#,
                "unknown field",
            ),
            (
                r#"{"op":"exec","argv":["ls"],"scratch":"h1"}"#,
                "unknown op",
            ),
            ("not json", "malformed"),
        ] {
            let err = parse_request(json.as_bytes(), &session())
                .err()
                .unwrap_or_else(|| panic!("accepted: {json}"));
            assert!(format!("{err:#}").contains(why), "{json}: {err:#}");
        }
        assert!(valid_scratch_id(&"a".repeat(64)));
        assert!(!valid_scratch_id(&"a".repeat(65)));
        let too_many: Vec<String> = (0..=MAX_HOSTS).map(|n| format!("\"h{n}.test\"")).collect();
        let json = format!(
            r#"{{"op":"run","argv":["ls"],"scratch":"h1","hosts":[{}]}}"#,
            too_many.join(",")
        );
        let err = parse_request(json.as_bytes(), &session()).err().unwrap();
        assert!(format!("{err:#}").contains("at most"), "{err:#}");
    }

    /// A request may name hosts, never addresses: each name goes into
    /// `--add-host` with the check's own loopback, right after the network
    /// flags, and nothing else about the template moves.
    #[test]
    fn hosts_resolve_to_the_checks_own_loopback() {
        let plain = run_op(r#"{"op":"run","argv":["ls"],"scratch":"h1"}"#).unwrap();
        let named = run_op(
            r#"{"op":"run","argv":["ls"],"scratch":"h1",
                "hosts":["s3.example.test","app.example.test","app.example.test"]}"#,
        )
        .unwrap();
        let mut expected = docker_run_args(&session(), "c", &plain);
        let after_network = expected.iter().position(|a| a == "--read-only").unwrap() + 1;
        expected.splice(
            after_network..after_network,
            [
                "--add-host",
                "app.example.test:127.0.0.1",
                "--add-host",
                "s3.example.test:127.0.0.1",
            ]
            .map(String::from),
        );
        assert_eq!(docker_run_args(&session(), "c", &named), expected);
    }

    /// The docker argument list is the contract: no network, read-only root,
    /// no capabilities or privilege gain, real limits, and exactly the
    /// workspace, toolchain, and this check's scratch mounted.
    #[test]
    fn docker_args_follow_the_fixed_template() {
        let req = run_op(
            r#"{"op":"run","argv":["cargo","test","--","--nocapture"],"scratch":"h1",
                "cwd":"/home/jason/code/app/crates/core","env":{"RUST_LOG":"debug"},
                "memory_mb":1024,"pids":128,"cpus":1.5,"timeout_secs":60}"#,
        )
        .unwrap();
        let args = docker_run_args(&session(), "arbox-check-4242-0000beef-7", &req);
        let scratch = "/home/jason/.arbox/checks/4242-0000beef/h1";
        assert_eq!(
            args,
            [
                "run",
                "-i",
                "--init",
                "--name",
                "arbox-check-4242-0000beef-7",
                "--label",
                "arbox.check.session=4242-0000beef",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "1000:1000",
                "--memory",
                "1024m",
                "--memory-swap",
                "1024m",
                "--pids-limit",
                "128",
                "--cpus",
                "1.5",
                "--ulimit",
                "fsize=1073741824",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=512m",
                "--mount",
                "type=bind,src=/home/jason/code/app,dst=/home/jason/code/app,readonly",
                "--mount",
                "type=bind,src=/home/jason/.rustup,dst=/home/jason/.rustup,readonly",
                "--mount",
                "type=bind,src=/home/jason/.cargo,dst=/home/jason/.cargo,readonly",
                "--mount",
                &format!("type=bind,src={scratch},dst={scratch}"),
                "--workdir",
                "/home/jason/code/app/crates/core",
                "-e",
                &format!("HOME={scratch}/home"),
                "-e",
                "LANG=C.UTF-8",
                "-e",
                "CARGO_NET_OFFLINE=true",
                "-e",
                &format!("CARGO_TARGET_DIR={scratch}/target"),
                "-e",
                "ARBOX_CHECK=1",
                "-e",
                "RUST_LOG=debug",
                "arbox:nix-noble-uid1000-0123abcd",
                "cargo",
                "test",
                "--",
                "--nocapture",
            ]
        );
    }

    /// A `--check-ro` dir is one more `read_only` entry: bound read-only at
    /// its own path, after the toolchain and before the check's scratch.
    #[test]
    fn check_ro_dirs_are_bound_read_only_at_their_own_path() {
        let mut s = session();
        s.target
            .read_only
            .push(PathBuf::from("/home/jason/.local/share/approck"));
        let req = run_op(r#"{"op":"run","argv":["ls"],"scratch":"h1"}"#).unwrap();
        let args = docker_run_args(&s, "c", &req);
        let mounts: Vec<&str> = args
            .windows(2)
            .filter(|pair| pair[0] == "--mount")
            .map(|pair| pair[1].as_str())
            .collect();
        assert_eq!(
            mounts,
            [
                "type=bind,src=/home/jason/code/app,dst=/home/jason/code/app,readonly",
                "type=bind,src=/home/jason/.rustup,dst=/home/jason/.rustup,readonly",
                "type=bind,src=/home/jason/.cargo,dst=/home/jason/.cargo,readonly",
                "type=bind,src=/home/jason/.local/share/approck,dst=/home/jason/.local/share/approck,readonly",
                "type=bind,src=/home/jason/.arbox/checks/4242-0000beef/h1,dst=/home/jason/.arbox/checks/4242-0000beef/h1",
            ]
        );
        assert!(mountable(Path::new("/home/jason/.local/share/approck")));
        assert!(!mountable(Path::new("/opt/a,readonly=false")));
    }

    /// A browser check is the same template plus a real `/dev/shm`, with
    /// larger defaults that explicit limits still override.
    #[test]
    fn browser_checks_add_shm_and_raise_defaults() {
        let plain = run_op(r#"{"op":"run","argv":["playwright","test"],"scratch":"b1"}"#).unwrap();
        let browser =
            run_op(r#"{"op":"run","argv":["playwright","test"],"scratch":"b1","browser":true}"#)
                .unwrap();
        assert_eq!(browser.limits.memory_mb, 4096);
        assert_eq!(browser.limits.pids, 2048);
        assert_eq!(browser.limits.timeout_secs, DEFAULT_LIMITS.timeout_secs);

        let same_limits = CheckRequest {
            limits: browser.limits,
            ..plain
        };
        let mut expected = docker_run_args(&session(), "c", &same_limits);
        let after_tmpfs = expected.iter().position(|a| a == "--tmpfs").unwrap() + 2;
        expected.splice(
            after_tmpfs..after_tmpfs,
            ["--shm-size".to_string(), "1g".to_string()],
        );
        assert_eq!(docker_run_args(&session(), "c", &browser), expected);

        let capped =
            run_op(r#"{"op":"run","argv":["x"],"scratch":"b1","browser":true,"memory_mb":1024}"#)
                .unwrap();
        assert_eq!(capped.limits.memory_mb, 1024);
    }

    #[test]
    fn default_cpus_never_exceed_the_host() {
        let mut s = session();
        s.max_cpus = 1.0;
        assert_eq!(s.defaults(false).cpus, 1.0);
        assert_eq!(s.defaults(true).cpus, 1.0);
        assert_eq!(s.defaults(false).memory_mb, DEFAULT_LIMITS.memory_mb);
    }

    #[test]
    fn frames_round_trip_and_oversized_frames_are_refused() {
        let mut buf = Vec::new();
        write_frame(&mut buf, FRAME_STDOUT, b"hello").unwrap();
        write_frame(&mut buf, FRAME_STDIN_END, b"").unwrap();
        let mut r = io::Cursor::new(buf);
        assert_eq!(
            read_frame(&mut r).unwrap(),
            Some((FRAME_STDOUT, b"hello".to_vec()))
        );
        assert_eq!(read_frame(&mut r).unwrap(), Some((FRAME_STDIN_END, vec![])));
        assert_eq!(read_frame(&mut r).unwrap(), None);

        let mut huge = vec![FRAME_STDIN];
        huge.extend((MAX_FRAME + 1).to_be_bytes());
        let err = read_frame(&mut io::Cursor::new(huge)).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn remove_tree_does_not_follow_planted_symlinks() {
        let dir = tempfile::tempdir().unwrap();
        let outside = dir.path().join("outside");
        std::fs::create_dir(&outside).unwrap();
        std::fs::write(outside.join("keep"), b"x").unwrap();
        let root = dir.path().join("scratch");
        let locked = root.join("h1").join("locked");
        std::fs::create_dir_all(&locked).unwrap();
        std::os::unix::fs::symlink(&outside, root.join("h1").join("link")).unwrap();
        std::fs::write(locked.join("f"), b"x").unwrap();
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o500)).unwrap();
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode();
        let outside_mode = mode(&outside);

        remove_tree(&root).unwrap();
        assert!(!root.exists());
        assert!(outside.join("keep").exists());
        assert_eq!(mode(&outside), outside_mode);
        // Already gone is fine.
        remove_tree(&root).unwrap();
    }

    #[test]
    fn session_liveness_follows_the_owning_pid() {
        assert!(session_alive(&format!("{}-00000000", std::process::id())));
        // Far above any real pid_max, so no such process.
        assert!(!session_alive("2147483646-00000000"));
        assert!(session_alive("not-a-session"));
    }

    /// End to end over the real socket, with a fake docker that echoes its
    /// stdin, writes to stderr, and exits 3.
    #[cfg(target_os = "linux")]
    #[test]
    fn runner_streams_a_check_and_reports_its_exit() {
        let home = tempfile::tempdir().unwrap();
        let docker = home.path().join("fake-docker");
        std::fs::write(
            &docker,
            "#!/bin/sh\n\
             case \"$1\" in\n\
               run) echo ran; cat; echo oops >&2; exit 3 ;;\n\
               inspect) echo false ;;\n\
               image) echo '[\"PATH=/usr/bin\",\"PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright\"]' ;;\n\
             esac\n",
        )
        .unwrap();
        std::fs::set_permissions(&docker, std::fs::Permissions::from_mode(0o755)).unwrap();

        let mut prepared = prepare(home.path(), false).unwrap();
        prepared.docker = docker;
        let socket = prepared.socket().to_path_buf();
        let scratch_root = prepared.scratch_root().to_path_buf();
        let running = prepared
            .start(Target {
                tag: "arbox:test".to_string(),
                uid: 1000,
                gid: 1000,
                workspace: home.path().join("ws"),
                read_only: vec![],
            })
            .unwrap();

        let mut conn = UnixStream::connect(&socket).unwrap();
        write_frame(
            &mut conn,
            FRAME_REQUEST,
            br#"{"op":"run","argv":["cat"],"scratch":"h1"}"#,
        )
        .unwrap();
        write_frame(&mut conn, FRAME_STDIN, b"hello\n").unwrap();
        write_frame(&mut conn, FRAME_STDIN_END, b"").unwrap();
        let (mut stdout, mut stderr) = (Vec::new(), Vec::new());
        let result = loop {
            match read_frame(&mut conn)
                .unwrap()
                .expect("runner hung up early")
            {
                (FRAME_STDOUT, d) => stdout.extend(d),
                (FRAME_STDERR, d) => stderr.extend(d),
                (FRAME_RESULT, d) => {
                    break serde_json::from_slice::<serde_json::Value>(&d).unwrap()
                }
                (kind, d) => panic!("{}: {}", char::from(kind), String::from_utf8_lossy(&d)),
            }
        };
        assert_eq!(stdout, b"ran\nhello\n");
        assert_eq!(stderr, b"oops\n");
        assert_eq!(result["exit_code"], 3);
        assert_eq!(result["timed_out"], false);
        assert_eq!(result["oom_killed"], false);
        assert!(scratch_root.join("h1").join("home").is_dir());

        // A request outside the contract gets an error frame, not a check.
        let mut conn = UnixStream::connect(&socket).unwrap();
        write_frame(&mut conn, FRAME_REQUEST, br#"{"op":"run","argv":["ls"]}"#).unwrap();
        let (kind, body) = read_frame(&mut conn).unwrap().unwrap();
        assert_eq!(kind, FRAME_ERROR);
        assert!(String::from_utf8_lossy(&body).contains("scratch id is required"));

        let mut conn = UnixStream::connect(&socket).unwrap();
        write_frame(&mut conn, FRAME_REQUEST, br#"{"op":"describe"}"#).unwrap();
        let (kind, body) = read_frame(&mut conn).unwrap().unwrap();
        assert_eq!(kind, FRAME_RESULT);
        let d: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(d["parallel"], 4);
        assert_eq!(d["maxima"]["memory_mb"], 8192);
        assert_eq!(d["browser_defaults"]["memory_mb"], 4096);
        assert_eq!(d["uid"], 1000);
        assert_eq!(
            d["env_names"],
            serde_json::json!([
                "ARBOX_CHECK",
                "CARGO_NET_OFFLINE",
                "CARGO_TARGET_DIR",
                "HOME",
                "HOSTNAME",
                "LANG",
                "PATH",
                "PLAYWRIGHT_BROWSERS_PATH"
            ])
        );

        drop(running);
        assert!(!scratch_root.exists());
        assert!(!socket.exists());
    }
}
