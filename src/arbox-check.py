#!/usr/bin/env python3
"""Run one command in a throwaway sandbox container via arbox's check runner."""

import argparse
import json
import os
import socket
import struct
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
       arbox-check describe"""


class Hangup(Exception):
    """The runner closed the connection mid-check."""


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
    run.add_argument("--memory-mb", type=int, metavar="N")
    run.add_argument("--pids", type=int, metavar="N")
    run.add_argument("--cpus", type=float, metavar="N")
    run.add_argument("--timeout", type=int, metavar="SECONDS", dest="timeout_secs")
    run.add_argument("--browser", action="store_true",
                     help="browser test: more memory and processes, and a 1 GiB /dev/shm")
    run.add_argument("command", nargs=argparse.REMAINDER, help="the command, after --")
    sub.add_parser("describe", help="print the sandbox every check runs in")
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


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        request = build_request(args)
    except ValueError as e:
        print(f"arbox-check: {e}", file=sys.stderr)
        return RUNNER_FAILED
    path = os.environ.get(SOCKET_ENV)
    if not path:
        print("arbox-check: no check runner in this session (start arbox with --check-runner)",
              file=sys.stderr)
        return RUNNER_FAILED
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.connect(path)
        except OSError as e:
            print(f"arbox-check: cannot reach the check runner at {path}: {e}", file=sys.stderr)
            return RUNNER_FAILED
        write_frame(sock, REQUEST, json.dumps(request).encode())
        if args.op == "run":
            stdin = sys.stdin.fileno()
            if os.isatty(stdin):
                # Checks are not interactive: a terminal would only block them.
                write_frame(sock, STDIN_END)
            else:
                threading.Thread(target=pump_stdin, args=(sock, stdin), daemon=True).start()
        try:
            while frame := read_frame(sock):
                kind, payload = frame
                if kind == STDOUT:
                    sys.stdout.buffer.write(payload)
                    sys.stdout.buffer.flush()
                elif kind == STDERR:
                    sys.stderr.buffer.write(payload)
                    sys.stderr.buffer.flush()
                elif kind == RESULT:
                    body = json.loads(payload)
                    if args.op == "describe":
                        print_description(body)
                        return 0
                    return report(body)
                elif kind == ERROR:
                    print(f"arbox-check: {json.loads(payload)['error']}", file=sys.stderr)
                    return RUNNER_FAILED
        except Hangup:
            pass
    print("arbox-check: the check runner closed the connection (did the arbox session end?)",
          file=sys.stderr)
    return RUNNER_FAILED


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Closing the socket is what tells the runner to kill the check.
        sys.exit(130)
