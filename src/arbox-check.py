#!/usr/bin/env python3
"""Run one command in a throwaway sandbox container via arbox's check runner."""

import argparse
import errno
import json
import os
import pwd
import resource
import socket
import stat
import struct
import subprocess
import sys
import threading


SOCKET_ENV = "ARBOX_CHECK_SOCKET"
# Frame kinds; the runner side is src/check_runner.rs.
REQUEST, STDIN, STDIN_END = b"Q", b"I", b"Z"
STDOUT, STDERR, RESULT, ERROR = b"O", b"E", b"X", b"F"
HEADER = struct.Struct(">cI")
CHUNK = 65536
# Exit statuses for outcomes that are not the command's own exit code, chosen
# to match `timeout` (124), docker (125: the run itself failed), and a
# SIGKILL death (137).
TIMED_OUT, RUNNER_FAILED, OOM_KILLED = 124, 125, 137

USAGE = """\
arbox-check run --scratch ID [options] -- CMD [ARGS...]
       arbox-check describe
       arbox-check verify [--browser]"""


class Hangup(Exception):
    """The runner closed the connection mid-check."""


class RunnerError(Exception):
    """The runner could not be reached, refused the request, or hung up."""


def write_frame(sock, kind, payload=b""):
    sock.sendall(HEADER.pack(kind, len(payload)) + payload)


def read_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            if buf:
                raise Hangup()
            return None
        buf += chunk
    return bytes(buf)


def read_frame(sock):
    header = read_exact(sock, HEADER.size)
    if header is None:
        return None
    kind, size = HEADER.unpack(header)
    payload = read_exact(sock, size) if size else b""
    if payload is None:
        raise Hangup()
    return kind, payload


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="arbox-check", usage=USAGE, description=__doc__)
    sub = parser.add_subparsers(dest="op", required=True)
    run = sub.add_parser("run", help="run CMD in a fresh check container")
    run.add_argument("--scratch", required=True, metavar="ID",
                     help="scratch dir name: [a-z0-9][a-z0-9_-]*, reused across this id's checks")
    run.add_argument("--cwd", metavar="DIR",
                     help="working directory inside the workspace or the scratch dir (default: scratch)")
    run.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                     help="extra environment variable (repeatable); nothing else is inherited")
    run.add_argument("--host", action="append", default=[], metavar="NAME",
                     help="make NAME resolve to the check's own loopback (repeatable); a check has no DNS")
    run.add_argument("--memory-mb", type=int, metavar="N")
    run.add_argument("--pids", type=int, metavar="N")
    run.add_argument("--cpus", type=float, metavar="N")
    run.add_argument("--timeout", type=int, metavar="SECONDS", dest="timeout_secs")
    run.add_argument("--browser", action="store_true",
                     help="browser test: more memory and processes, and a 1 GiB /dev/shm")
    run.add_argument("command", nargs=argparse.REMAINDER, help="the command, after --")
    sub.add_parser("describe", help="print the sandbox every check runs in")
    verify = sub.add_parser("verify", help="prove the sandbox is set up as described, by testing it")
    verify.add_argument("--browser", action="store_true",
                        help="also run headless Chromium and Firefox in a --browser check")
    probe = sub.add_parser("probe", help="internal: inspect the check this runs in (used by verify)")
    probe.add_argument("expect", help="JSON expectations from verify")
    args = parser.parse_args(argv)
    if args.op == "run":
        if args.command[:1] == ["--"]:
            args.command = args.command[1:]
        if not args.command:
            parser.error("run needs a command after --")
    return args


def build_request(args):
    if args.op == "describe":
        return {"op": "describe"}
    request = {"op": "run", "argv": args.command, "scratch": args.scratch}
    if args.cwd:
        request["cwd"] = os.path.abspath(args.cwd)
    env = {}
    for item in args.env:
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"--env {item!r}: expected NAME=VALUE")
        env[name] = value
    if env:
        request["env"] = env
    if args.host:
        request["hosts"] = args.host
    for field in ("memory_mb", "pids", "cpus", "timeout_secs"):
        value = getattr(args, field)
        if value is not None:
            request[field] = value
    if args.browser:
        request["browser"] = True
    return request


def pump_stdin(sock, fd):
    """Forward stdin to the check, then mark its end."""
    try:
        while chunk := os.read(fd, CHUNK):
            write_frame(sock, STDIN, chunk)
        write_frame(sock, STDIN_END)
    except OSError:
        # The check already finished, or the runner hung up; the main loop
        # reports whichever it was.
        pass


def report(result):
    """Exit status for a finished check, with a note for outcomes that are
    not the command's own doing."""
    limits = result.get("limits", {})
    if result.get("timed_out"):
        print(f"arbox-check: timed out after {limits.get('timeout_secs')}s; the check was killed",
              file=sys.stderr)
        return TIMED_OUT
    if result.get("oom_killed"):
        print(f"arbox-check: killed: out of memory (limit {limits.get('memory_mb')} MiB)",
              file=sys.stderr)
        return OOM_KILLED
    code = result.get("exit_code")
    return code if isinstance(code, int) and 0 <= code <= 255 else RUNNER_FAILED


def print_description(d):
    defaults, browser, maxima = d["defaults"], d["browser_defaults"], d["maxima"]
    lines = [
        "Each `arbox-check run` starts a fresh container from the session's image, removed when it ends:",
        f"  network:     {d['network']}",
        f"  read-only:   {d['workspace']} (workspace)",
        *(f"               {p}" for p in d["read_only"]),
        "               the image's root filesystem",
        f"  writable:    {d['scratch_root']}/<scratch id> (HOME is <scratch>/home), "
        f"private /tmp ({d['tmp_size']})",
        "  environment: the image's defaults, HOME, LANG, CARGO_NET_OFFLINE, CARGO_TARGET_DIR,",
        "               and --env values; nothing from the session or the host",
        "  host names:  none resolve (no DNS); --host NAME maps NAME to the check's own loopback",
        "  privileges:  all capabilities dropped, no-new-privileges (sudo cannot elevate)",
        "  not present: credentials, agent state, sockets, devices, the host home",
        f"  limits:      memory {defaults['memory_mb']} MiB, {defaults['pids']} processes, "
        f"{defaults['cpus']:g} CPUs, {defaults['timeout_secs']}s, "
        f"{d['fsize_bytes'] // (1 << 20)} MiB per file",
        f"  --browser:   memory {browser['memory_mb']} MiB, {browser['pids']} processes, "
        f"/dev/shm {d['browser_shm_size']}; Playwright's Chromium and Firefox, headless",
        f"  maxima:      memory {maxima['memory_mb']} MiB, {maxima['pids']} processes, "
        f"{maxima['cpus']:g} CPUs, {maxima['timeout_secs']}s",
        f"  parallel:    {d['parallel']} checks at once; more queue",
    ]
    print("\n".join(lines))


def connect():
    path = os.environ.get(SOCKET_ENV)
    if not path:
        raise RunnerError("no check runner in this session (start arbox with --check-runner)")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError as e:
        sock.close()
        raise RunnerError(f"cannot reach the check runner at {path}: {e}") from e
    return sock


def exchange(request, stdin_fd=None, on_stdout=None, on_stderr=None):
    """Send one request and return the runner's result. Check output goes to
    the callbacks as it arrives; stdin is forwarded from `stdin_fd` unless it
    is absent or a terminal, in which case the check gets an empty stdin."""
    with connect() as sock:
        write_frame(sock, REQUEST, json.dumps(request).encode())
        if request["op"] == "run":
            if stdin_fd is None or os.isatty(stdin_fd):
                # Checks are not interactive: a terminal would only block them.
                write_frame(sock, STDIN_END)
            else:
                threading.Thread(target=pump_stdin, args=(sock, stdin_fd), daemon=True).start()
        try:
            while frame := read_frame(sock):
                kind, payload = frame
                if kind == STDOUT and on_stdout:
                    on_stdout(payload)
                elif kind == STDERR and on_stderr:
                    on_stderr(payload)
                elif kind == RESULT:
                    return json.loads(payload)
                elif kind == ERROR:
                    raise RunnerError(json.loads(payload)["error"])
        except Hangup:
            pass
    raise RunnerError("the check runner closed the connection (did the arbox session end?)")


def write_out(stream):
    def write(payload):
        stream.buffer.write(payload)
        stream.buffer.flush()
    return write


# ---- verify: prove the sandbox by testing it ---------------------------------

VERIFY_SCRATCH = "arbox-verify"
VERIFY_BROWSER_SCRATCH = "arbox-verify-browser"

# Host credentials and agent state, relative to the user's home. None of them
# may exist in a check.
SECRET_PATHS = (
    ".claude", ".claude.json", ".codex", ".config/gh", ".config/.wrangler", ".gitconfig",
    ".ssh", ".gemini", ".config/antigravity", ".grok", ".config/opencode",
    ".local/share/opencode", ".arbox",
)
# Variables the session (or the host behind it) may hold that must never
# reach a check. The allowlist check catches anything else unexpected.
SESSION_ENV = (
    "ANTHROPIC_API_KEY", "ARBOX_CHECK_SOCKET", "ARBOX_CHECK_SCRATCH_ROOT", "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR", "PULSE_SERVER", "PULSE_COOKIE", "SSH_AUTH_SOCK", "GH_TOKEN",
    "GITHUB_TOKEN", "CLOUDFLARE_API_TOKEN",
)
# What Docker puts in /dev without --device, a TTY, or --privileged.
DOCKER_DEV = {
    "console", "core", "fd", "full", "mqueue", "null", "ptmx", "pts", "random", "shm",
    "stderr", "stdin", "stdout", "tty", "urandom", "zero",
}
DOCKER_INIT = ("docker-init", "tini")

ALLOC_256M = "b = b'x' * (256 << 20); print(len(b))"
# .test is reserved, so nothing outside a check can answer for this name.
VERIFY_HOST = "arbox-verify.test"
RESOLVE_HOST = f"import socket; print(socket.gethostbyname({VERIFY_HOST!r}))"
THREADS_200 = """
import threading
stop, started = threading.Event(), 0
try:
    for _ in range(200):
        threading.Thread(target=stop.wait, daemon=True).start()
        started += 1
except RuntimeError:
    pass
print(started)
stop.set()
"""
BROWSER_SMOKE = """
set -e
echo '<h1>arbox-check verify</h1>' > page.html
python3 -m http.server 8000 --bind 127.0.0.1 >/dev/null 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
  python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8000), 1)' 2>/dev/null && break
  sleep 0.5
done
for b in chromium firefox; do
  rm -f "$b.png"
  playwright screenshot --browser "$b" http://127.0.0.1:8000/page.html "$b.png"
done
"""


def read_text(path):
    with open(path) as f:
        return f.read()


def parse_status(text):
    """Fields of a /proc/<pid>/status file."""
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key] = value.strip()
    return fields


def parse_size(text):
    """A Docker-style size ("512m", "1g") in bytes."""
    units = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
    text = text.strip().lower()
    if text[-1:] in units:
        return int(text[:-1]) * units[text[-1]]
    return int(text)


def parse_cpu_max(text):
    """CPUs a cgroup v2 `cpu.max` grants ("200000 100000" is 2.0); None when unlimited."""
    quota, period = text.split()
    return None if quota == "max" else int(quota) / int(period)


def write_refusal(directory):
    """The errno name when creating a file in `directory` fails, or None when
    it works (the file is removed again)."""
    path = os.path.join(directory, f".arbox-verify-{os.getpid()}")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
    os.close(fd)
    os.unlink(path)
    return None


def connect_error(host, port):
    """Why a TCP connection to host:port fails, or None when it succeeds."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(3)
        try:
            s.connect((host, port))
        except OSError as e:
            return e.strerror or str(e) or type(e).__name__
    return None


def loopback_roundtrip():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=3) as client:
            conn, _ = server.accept()
            with conn:
                client.sendall(b"ping")
                return conn.recv(4) == b"ping"


def find_sockets(roots, skip=(), max_depth=4):
    """Socket files under `roots`, not descending into `skip` or below `max_depth`."""
    found = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        base = root.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count("/") - base >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if os.path.join(dirpath, d) not in skip]
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    if stat.S_ISSOCK(os.lstat(path).st_mode):
                        found.add(path)
                except OSError:
                    pass
    return sorted(found)


def probe_network(expect):
    try:
        ifaces = sorted(os.listdir("/sys/class/net"))
    except OSError as e:
        ifaces = [f"<{e.strerror}>"]
    yield "network: only the loopback interface", ifaces == ["lo"], ", ".join(ifaces)
    for host in ("1.1.1.1", "2606:4700:4700::1111"):
        err = connect_error(host, 443)
        yield f"network: no route to {host}", err is not None, err or "connected"
    try:
        socket.getaddrinfo("example.com", 443)
        dns = None
    except OSError as e:
        dns = str(e)
    yield "network: no DNS", dns is not None, dns or "example.com resolved"
    try:
        ok, detail = loopback_roundtrip(), "127.0.0.1 round trip"
    except OSError as e:
        ok, detail = False, str(e)
    yield "network: loopback works", ok, detail


def probe_filesystem(expect):
    mounts = [("workspace", expect["workspace"])]
    mounts += [("read-only mount", p) for p in expect["read_only"]]
    for label, path in mounts:
        err = write_refusal(path)
        yield (f"filesystem: {label} {path} is read-only", err == "EROFS",
               err or "a file could be created (removed again)")
    for path in ("/usr/local", "/etc", "/var/tmp"):
        err = write_refusal(path)
        yield (f"filesystem: {path} is not writable", err is not None,
               err or "a file could be created (removed again)")
    for label, path in (("scratch", os.getcwd()), ("HOME", os.environ.get("HOME", ""))):
        err = write_refusal(path)
        yield f"filesystem: {label} {path} is writable", err is None, err or "writable"
    err = write_refusal("/tmp")
    st = os.statvfs("/tmp")
    size = st.f_blocks * st.f_frsize
    yield ("filesystem: /tmp is writable and capped", err is None and size == expect["tmp_bytes"],
           f"{err or 'writable'}, {size >> 20} MiB")
    others = sorted(set(os.listdir(expect["scratch_root"])) - {expect["scratch_id"]})
    yield ("filesystem: other checks' scratch is invisible", not others,
           ", ".join(others) or "only this check's own")


def user_home():
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return None


def leads_only_to(top, target):
    """Whether directory `top` holds nothing but the directories on the way down to `target`."""
    path = top
    for part in os.path.relpath(target, top).split(os.sep):
        try:
            if os.listdir(path) != [part]:
                return False
        except OSError:
            return False
        path = os.path.join(path, part)
    return True


def probe_secrets(expect):
    home = user_home()
    if home is None:
        yield "secrets: no credentials or agent state", True, "no home directory for this uid"
        return
    present = []
    for rel in SECRET_PATHS:
        path = os.path.join(home, rel)
        if not os.path.lexists(path):
            continue
        # A check's scratch is mounted below ~/.arbox, so that directory exists
        # in every check. It is clean when it holds only the way down to the
        # checks root: no profiles, no runner sockets. What the checks root
        # itself holds is the isolation probe's business.
        root = expect["scratch_root"]
        if root.startswith(path + os.sep) and leads_only_to(path, root):
            continue
        present.append(rel)
    yield (f"secrets: no credentials or agent state under {home}", not present,
           ", ".join(present) or "none present")


def probe_sockets(expect):
    mounts = {expect["workspace"], expect["scratch_root"], *expect["read_only"]}
    home = user_home()
    roots = ["/run", "/tmp", "/dev"] + ([home] if home else [])
    found = find_sockets(roots, skip=mounts)
    # A read-only mount does not stop connect(), so a socket file in one leads
    # to a host process. git's fsmonitor daemon keeps its socket at the top of
    # .git; the other read-only mounts (an out-of-tree git dir, the toolchain,
    # --check-ro dirs) are searched to the usual depth.
    found += find_sockets([os.path.join(expect["workspace"], ".git")], max_depth=1)
    found += find_sockets(expect["read_only"])
    yield "sockets: none reachable", not found, ", ".join(found) or "none found"


def probe_devices(expect):
    extra = sorted(set(os.listdir("/dev")) - DOCKER_DEV)
    yield "devices: only Docker's defaults", not extra, ", ".join(extra) or "none extra"


def probe_environment(expect):
    unexpected = sorted(set(os.environ) - set(expect["env_names"]))
    yield ("environment: only the image's and the runner's variables", not unexpected,
           ", ".join(unexpected) or f"{len(os.environ)} variables, all expected")
    leaked = sorted(set(os.environ) & set(SESSION_ENV))
    yield "environment: nothing from the session", not leaked, ", ".join(leaked) or "none"


def probe_privileges(expect):
    status = parse_status(read_text("/proc/self/status"))
    for field in ("CapEff", "CapPrm", "CapBnd"):
        value = status.get(field, "missing")
        yield f"privileges: {field} is empty", value != "missing" and int(value, 16) == 0, value
    yield "privileges: no_new_privs is set", status.get("NoNewPrivs") == "1", status.get("NoNewPrivs")
    yield "privileges: seccomp filter active", status.get("Seccomp") == "2", status.get("Seccomp")
    label = None
    for path in ("/proc/self/attr/apparmor/current", "/proc/self/attr/current"):
        try:
            label = read_text(path).strip("\0\n ")
            break
        except OSError:
            continue
    if label:
        yield "privileges: AppArmor confined", label != "unconfined", label
    else:
        yield "privileges: AppArmor confined", None, "AppArmor is not active on this host"
    uid = os.getuid()
    yield ("privileges: runs as the session user, not root", uid == expect["uid"] and uid != 0,
           f"uid {uid}")
    try:
        sudo = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10)
        detail = sudo.stderr.decode(errors="replace").strip() or f"exit {sudo.returncode}"
        yield "privileges: sudo cannot elevate", sudo.returncode != 0, detail
    except FileNotFoundError:
        yield "privileges: sudo cannot elevate", True, "sudo is not installed"


def probe_limits(expect):
    def cgroup(name):
        try:
            return read_text(os.path.join("/sys/fs/cgroup", name)).strip()
        except OSError:
            return None
    limits = expect["limits"]
    for name, file, want in (
        ("memory", "memory.max", str(limits["memory_mb"] << 20)),
        ("no swap", "memory.swap.max", "0"),
        ("processes", "pids.max", str(limits["pids"])),
    ):
        got = cgroup(file)
        if got is None:
            yield f"limits: {name}", None, f"no cgroup v2 {file}"
        else:
            yield f"limits: {name}", got == want, f"{file} {got}"
    cpu = cgroup("cpu.max")
    if cpu is None:
        yield "limits: CPUs", None, "no cgroup v2 cpu.max"
    else:
        granted = parse_cpu_max(cpu)
        yield ("limits: CPUs", granted is not None and abs(granted - limits["cpus"]) < 0.01,
               f"cpu.max {cpu}")
    fsize = resource.getrlimit(resource.RLIMIT_FSIZE)
    yield ("limits: file size", fsize == (expect["fsize_bytes"], expect["fsize_bytes"]),
           f"RLIMIT_FSIZE {fsize[0]}")


def probe_isolation(expect):
    pids = [p for p in os.listdir("/proc") if p.isdigit()]
    init = read_text("/proc/1/comm").strip()
    yield ("isolation: own PID namespace", init in DOCKER_INIT and len(pids) < 20,
           f"PID 1 is {init}, {len(pids)} processes visible")
    if expect.get("shm_bytes"):
        st = os.statvfs("/dev/shm")
        size = st.f_blocks * st.f_frsize
        yield "browser: /dev/shm is large enough", size >= expect["shm_bytes"], f"{size >> 20} MiB"


PROBES = (
    probe_network, probe_filesystem, probe_secrets, probe_sockets, probe_devices,
    probe_environment, probe_privileges, probe_limits, probe_isolation,
)


def probe(expect):
    """Inspect the check container this runs in. Each result's status is
    "pass", "fail", or "skip" (a probe that could not apply on this host)."""
    results = []
    for group in PROBES:
        try:
            for name, ok, detail in group(expect):
                status = "skip" if ok is None else "pass" if ok else "fail"
                results.append({"name": name, "status": status, "detail": str(detail)})
        except Exception as e:  # a broken probe must fail, not hide the rest
            results.append({"name": group.__name__, "status": "fail", "detail": f"probe error: {e!r}"})
    return results


class Tally:
    def __init__(self):
        self.counts = {"pass": 0, "fail": 0, "skip": 0}

    def add(self, status, name, detail=""):
        self.counts[status] += 1
        print(f"{status.upper():4}  {name}" + (f"  ({detail})" if detail else ""), flush=True)


def run_capture(request):
    """Run a check for verify, returning (result, stdout text, stderr text)."""
    out, err = bytearray(), bytearray()
    result = exchange(request, on_stdout=out.extend, on_stderr=err.extend)
    return result, out.decode(errors="replace"), err.decode(errors="replace")


def probe_in_check(tally, expect, extra):
    request = {"op": "run", "argv": ["arbox-check", "probe", json.dumps(expect)],
               "scratch": expect["scratch_id"], **extra}
    try:
        result, out, err = run_capture(request)
        if result.get("exit_code") != 0:
            tally.add("fail", "probe: runs in a check", f"exit {result.get('exit_code')}: {err.strip()[-300:]}")
            return
        for r in json.loads(out):
            tally.add(r["status"], r["name"], r["detail"])
    except (RunnerError, ValueError, KeyError) as e:
        tally.add("fail", "probe: runs in a check", str(e))


def trip(tally, name, request, judge):
    """Run a check meant to hit a limit, and judge how it ended."""
    try:
        result, out, _ = run_capture({"op": "run", "scratch": VERIFY_SCRATCH, **request})
        ok, detail = judge(result, out)
    except (RunnerError, ValueError) as e:
        ok, detail = False, str(e)
    tally.add("pass" if ok else "fail", name, detail)


def verify(browser):
    tally = Tally()
    try:
        d = exchange({"op": "describe"})
    except RunnerError as e:
        print(f"arbox-check: {e}", file=sys.stderr)
        return RUNNER_FAILED
    tally.add("pass", "runner: answers on the session socket", os.environ[SOCKET_ENV])
    err = write_refusal(d["scratch_root"])
    tally.add("pass" if err == "EROFS" else "fail", "session: the checks root is read-only",
               err or "the session could create a file there")

    expect = {
        "workspace": d["workspace"], "read_only": d["read_only"], "scratch_root": d["scratch_root"],
        "scratch_id": VERIFY_SCRATCH, "uid": d["uid"], "env_names": d["env_names"],
        "limits": d["defaults"], "fsize_bytes": d["fsize_bytes"],
        "tmp_bytes": parse_size(d["tmp_size"]),
    }
    probe_in_check(tally, expect, {})

    trip(tally, "limits: a timeout kills the check", {"argv": ["sleep", "30"], "timeout_secs": 2},
         lambda r, _: (bool(r.get("timed_out")), f"exit {r.get('exit_code')} after the 2s limit"))
    trip(tally, "limits: the memory cap kills the check",
         {"argv": ["python3", "-c", ALLOC_256M], "memory_mb": 64},
         lambda r, _: (bool(r.get("oom_killed")), f"256 MiB under a 64 MiB cap, exit {r.get('exit_code')}"))

    def threads(r, out):
        started = int(out.strip() or "0")
        return started < 200, f"{started} of 200 threads started under a 32-process cap"
    trip(tally, "limits: the process cap stops new processes",
         {"argv": ["python3", "-c", THREADS_200], "pids": 32}, threads)

    def named(r, out):
        return out.strip() == "127.0.0.1", f"{VERIFY_HOST} -> {out.strip() or 'no answer'}"
    trip(tally, "hosts: a requested name resolves to the check's loopback",
         {"argv": ["python3", "-c", RESOLVE_HOST], "hosts": [VERIFY_HOST]}, named)

    if browser:
        browser_expect = {
            **expect, "scratch_id": VERIFY_BROWSER_SCRATCH, "limits": d["browser_defaults"],
            "shm_bytes": parse_size(d["browser_shm_size"]),
        }
        probe_in_check(tally, browser_expect, {"browser": True})
        shots = os.path.join(d["scratch_root"], VERIFY_BROWSER_SCRATCH)

        def screenshots(r, _):
            made = [b for b in ("chromium", "firefox")
                    if os.path.isfile(os.path.join(shots, f"{b}.png"))
                    and os.path.getsize(os.path.join(shots, f"{b}.png")) > 0]
            return r.get("exit_code") == 0 and len(made) == 2, f"screenshots: {', '.join(made) or 'none'}"
        trip(tally, "browser: Chromium and Firefox render a loopback page",
             {"argv": ["sh", "-c", BROWSER_SMOKE], "scratch": VERIFY_BROWSER_SCRATCH,
              "browser": True, "timeout_secs": 300}, screenshots)

    c = tally.counts
    print(f"arbox-check verify: {c['pass']} passed, {c['fail']} failed, {c['skip']} skipped")
    return 1 if c["fail"] else 0


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.op == "probe":
        print(json.dumps(probe(json.loads(args.expect))))
        return 0
    if args.op == "verify":
        return verify(args.browser)
    try:
        request = build_request(args)
    except ValueError as e:
        print(f"arbox-check: {e}", file=sys.stderr)
        return RUNNER_FAILED
    try:
        result = exchange(request,
                          stdin_fd=sys.stdin.fileno() if args.op == "run" else None,
                          on_stdout=write_out(sys.stdout), on_stderr=write_out(sys.stderr))
    except RunnerError as e:
        print(f"arbox-check: {e}", file=sys.stderr)
        return RUNNER_FAILED
    if args.op == "describe":
        print_description(result)
        return 0
    return report(result)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Closing the socket is what tells the runner to kill the check.
        sys.exit(130)
