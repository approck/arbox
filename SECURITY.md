# Security policy

## Reporting a vulnerability

Please **do not open a public GitHub issue** for security-sensitive reports.
Instead, email the maintainers at:

> **security@appcove.com**

Include:

- A description of the issue and its impact.
- Steps to reproduce (or a proof of concept).
- Your assessment of who is affected and under what conditions.
- Whether you'd like to be credited in the fix announcement.

We'll acknowledge receipt within a few business days and follow up with a
timeline once the issue has been triaged.

## Scope

`arbox` is a sandbox for running development tools, including LLM agents,
against your real source tree while exposing only a deliberate set of host
paths. The threat model and what's in/out of scope is documented in the
[README's Security model section](README.md#security-model). In short:

**In scope**

- Anything that lets a process inside the container modify host files outside
  the explicitly-mounted set.
- Bypasses of read-only mounts such as `~/.rustup`, `~/.local/bin`, or
  `~/.local/share/claude`.
- Anything that exposes more host IPC or hardware than the documented opt-in
  mounts: the Wayland display socket (default-on, withheld with
  `--no-mount-wayland`), `/dev/dri` render nodes under `--gpu`, sound under
  `--audio` / `--voice`, USB serial under `--serial`, the ssh-agent socket
  and `~/.ssh/known_hosts` / `~/.ssh/config` under `--ssh-agent`. Any other
  file under `~/.ssh` reaching the container, or either of those two being
  writable, is in scope.
- Any of the opt-in ones reaching the container without its flag, the
  Wayland socket reaching it under `--no-mount-wayland`, or a `card*` node
  reaching it at all.
- Under `--check-runner`: anything a request through the runner socket can
  obtain beyond the fixed check template in
  [src/arbox-check.md](src/arbox-check.md) — a network, a mount, a device, a
  capability, another image, writes outside the check's own scratch dir, a
  host name that resolves anywhere but the check's own loopback — or the
  runner socket reaching a container launched without the flag.
- Under `--check-ro`: a path reaching a check although it is the home
  directory, a credential or agent-state path, or a path the session can
  write; or any further host directory reaching a check without the flag.
- Code execution on the host triggered by something that should run only
  inside the container, such as a malicious build script.
- Privilege escalation on the host that the tool's design enables.
- Vulnerabilities in `arbox` itself: command injection through Docker build
  arguments, Docker run arguments, git path handling, or user argument
  forwarding.

**Out of scope**

- Container escape vulnerabilities in Docker, runc, containerd, or the Linux
  kernel. Report those upstream.
- Risks inherent to the design and called out in the README, such as a
  compromised agent modifying the mounted project, `~/.cargo`, or any of the
  read-write agent state mounts (`~/.claude`, `~/.claude.json`, `~/.codex`,
  `~/.config/opencode`, `~/.local/share/opencode`, `~/.gemini`,
  `~/.config/antigravity`, `~/.grok`, and the wrangler and gh config dirs
  under their own verbs or `--mount-<tool>`).
- A check container under `--check-runner` connecting to a host process
  through a socket file that lives inside the workspace (git's fsmonitor
  daemon, for one): the workspace is mounted read-only, which does not stop
  `connect()`. `arbox-check verify` reports such sockets.
- Target code in a check reading a directory the host user named with
  `--check-ro`, or connecting to a socket file inside it. Naming the
  directory is the grant.
- Windows, clipboard access, and anything else a Wayland client can do
  through the Wayland socket mount; GPU access under `--gpu`, including the
  DRM driver attack surface and cross-process GPU memory leaks it brings, and
  on NVIDIA hosts everything the NVIDIA Container Toolkit mounts under
  `--gpus all`.
- Signing with, adding to, or removing keys from the host ssh-agent under
  `--ssh-agent`.
- Anything that requires the attacker to already have host shell.
- Network access from inside the session container. `arbox` intentionally
  uses host networking. (Check containers under `--check-runner` have no
  network; one that does is in scope.)

## Supported versions

The project is pre-1.0. Only the `main` branch receives security fixes. Once
tagged releases exist, this section will be updated.
