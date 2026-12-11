use anyhow::{bail, Context, Result};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::dockerfile::BUILD_FILES;
use crate::host::{self, HostContext};

/// How aggressively `docker build` should bypass its layer cache.
#[derive(Clone, Copy)]
enum BuildMode {
    /// Plain cached build — used by the auto-bootstrap on first launch. The
    /// agents come out at whatever version the cached layers already hold.
    Cached,
    /// Cached build, but pass a fresh `AGENT_REFRESH` token so the five agent
    /// layers (plus the cheap user-setup steps below them) re-run and pull
    /// their latest versions. Every expensive layer above the cache-bust
    /// barrier — apt, node, Playwright, the baked rustup toolchain on
    /// Windows/macOS — stays cached.
    RefreshAgents,
    /// `--no-cache`: re-run every layer from scratch (apt, node, the
    /// Playwright browser downloads, everything).
    Full,
}

/// 8-hex-char fingerprint of the embedded build inputs. Mixed into the
/// image tag so that editing the Dockerfile, the Codex wrapper, or the
/// `arbox-check` client automatically invalidates the cached image so the
/// next launch verb rebuilds.
/// SipHash-1-3 with a fixed key is plenty for a
/// "did the bytes change" check.
fn dockerfile_hash() -> String {
    build_files_hash(&BUILD_FILES)
}

fn build_files_hash(files: &[(&str, &str)]) -> String {
    let mut h = DefaultHasher::new();
    files.hash(&mut h);
    format!("{:08x}", h.finish() & 0xffff_ffff)
}

/// Tag prefix shared by every arbox image for the current host (platform +
/// codename + uid). Used by `clean` to wipe stale images when the
/// Dockerfile-hash changes.
///
/// The platform segment (`win`/`mac`/`nix`) matters because builds for
/// different host platforms can otherwise collide: the embedded Dockerfile
/// bytes are identical (same `dockerfile_hash`), but Windows and macOS bake
/// rustup into the image (`BAKE_RUSTUP=true`) while Linux mounts it from the
/// host. Without this segment, a shared Docker Desktop/WSL2 daemon would let
/// `ensure_built` serve the wrong-platform image.
pub fn tag_prefix(host: &HostContext) -> String {
    let plat = if cfg!(target_family = "windows") {
        "win"
    } else if cfg!(target_os = "macos") {
        "mac"
    } else {
        "nix"
    };
    format!("arbox:{plat}-{}-uid{}-", host.distro_codename, host.uid)
}

/// `arbox:<plat>-<distro_codename>-uid<uid>-<dockerfile_hash>`. Two users on
/// the same machine, two machines on different Ubuntu releases, two host
/// platforms, or builds with different embedded inputs all get distinct tags.
pub fn tag(host: &HostContext) -> String {
    format!("{}{}", tag_prefix(host), dockerfile_hash())
}

pub fn image_exists(tag: &str) -> Result<bool> {
    Ok(Command::new("docker")
        .args(["image", "inspect", tag])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .context("running `docker image inspect`")?
        .success())
}

/// Build the image if it isn't already present. Used by every launch verb so
/// the first invocation on a fresh host self-bootstraps.
pub fn ensure_built(host: &HostContext) -> Result<String> {
    let t = tag(host);
    if image_exists(&t)? {
        return Ok(t);
    }
    eprintln!("[arbox] image {t} not found — building from embedded Dockerfile…");
    build_with_args(host, &t, BuildMode::Cached)?;
    if !image_exists(&t)? {
        bail!("docker build completed but image {t} is still missing");
    }
    Ok(t)
}

/// Refresh the baked-in agents (claude, codex, opencode, agy, grok) to their
/// latest published versions by rebuilding the image's agent layers in place.
///
/// The image keeps the same tag, so launch verbs pick up the refreshed agents
/// automatically. By default only the agent layers re-run (a fresh
/// `AGENT_REFRESH` cache-bust token is passed to `docker build`); `full`
/// re-runs every layer from scratch with `--no-cache`.
pub fn update_image(full: bool) -> Result<()> {
    let host = host::detect()?;
    host::require_supported_distro(&host)?;
    let t = tag(&host);
    if full {
        eprintln!("[arbox] full rebuild of {t} (--no-cache)…");
        build_with_args(&host, &t, BuildMode::Full)
    } else {
        eprintln!("[arbox] refreshing agents in {t} to their latest versions…");
        build_with_args(&host, &t, BuildMode::RefreshAgents)
    }
}

/// Seconds since the Unix epoch, used as the `AGENT_REFRESH` cache-bust token.
/// Any value distinct from the previous build invalidates the agent layers; a
/// monotonically-increasing timestamp guarantees that.
fn refresh_token() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn build_with_args(host: &HostContext, t: &str, mode: BuildMode) -> Result<()> {
    let dir = tempfile::tempdir().context("creating build context tempdir")?;
    let dockerfile_path = dir.path().join("Dockerfile");
    for (name, contents) in BUILD_FILES {
        let path = dir.path().join(name);
        std::fs::write(&path, contents).with_context(|| format!("writing {}", path.display()))?;
    }

    let home_str = crate::path::to_container(&host.home)?;

    let mut cmd = Command::new("docker");
    cmd.arg("build")
        .arg("--tag")
        .arg(t)
        .arg("--build-arg")
        .arg(format!("HOST_DISTRO_CODENAME={}", host.distro_codename))
        .arg("--build-arg")
        .arg(format!("HOST_UID={}", host.uid))
        .arg("--build-arg")
        .arg(format!("HOST_GID={}", host.gid))
        .arg("--build-arg")
        .arg(format!("HOST_USER={}", host.username))
        .arg("--build-arg")
        .arg(format!("HOST_HOME={}", home_str));
    if cfg!(target_family = "windows") {
        cmd.args(["--build-arg", "WINDOWS_HOST=true"]);
    }
    if host::bakes_rustup() {
        cmd.args(["--build-arg", "BAKE_RUSTUP=true"])
            .args(["--build-arg", "CARGO_HOME=/usr/local/cargo"])
            .args(["--build-arg", "RUSTUP_HOME=/usr/local/rustup"]);
    } else {
        cmd.args(["--build-arg", &format!("CARGO_HOME={}/.cargo", home_str)])
            .args(["--build-arg", &format!("RUSTUP_HOME={}/.rustup", home_str)]);
    }
    match mode {
        BuildMode::Cached => {}
        BuildMode::RefreshAgents => {
            cmd.arg("--build-arg")
                .arg(format!("AGENT_REFRESH={}", refresh_token()));
        }
        BuildMode::Full => {
            cmd.arg("--no-cache");
        }
    }
    cmd.arg("-f").arg(&dockerfile_path);
    cmd.arg(dir.path());
    cmd.stdout(Stdio::inherit()).stderr(Stdio::inherit());

    let status = cmd.status().context("running `docker build`")?;
    if !status.success() {
        bail!("docker build failed with {status}");
    }
    Ok(())
}

/// Remove every arbox image for the current host. This includes the
/// currently-tagged image and any stale ones from earlier Dockerfile
/// revisions (whose tags differ only in the dockerfile_hash suffix). Check
/// containers and runner dirs left by a killed `--check-runner` session go
/// first, since a stopped container still pins its image.
pub fn clean() -> Result<()> {
    let host = host::detect()?;
    #[cfg(target_family = "unix")]
    crate::check_runner::clean_stale(&host.home)?;
    let prefix = tag_prefix(&host);

    let listing = Command::new("docker")
        .args(["images", "--format", "{{.Repository}}:{{.Tag}}", "arbox"])
        .output()
        .context("running `docker images` to enumerate arbox tags")?;
    if !listing.status.success() {
        bail!(
            "`docker images` failed: {}",
            String::from_utf8_lossy(&listing.stderr).trim()
        );
    }
    let stdout = String::from_utf8_lossy(&listing.stdout);
    let to_remove: Vec<&str> = stdout
        .lines()
        .map(|l| l.trim())
        .filter(|l| l.starts_with(&prefix))
        .collect();

    if to_remove.is_empty() {
        eprintln!("[arbox] no arbox images for this host present");
        return Ok(());
    }

    eprintln!("[arbox] removing {} image(s):", to_remove.len());
    for t in &to_remove {
        eprintln!("  {t}");
    }
    let mut cmd = Command::new("docker");
    cmd.arg("rmi");
    for t in &to_remove {
        cmd.arg(t);
    }
    let status = cmd
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .status()
        .context("running `docker rmi`")?;
    if !status.success() {
        bail!("docker rmi failed with {status}");
    }
    Ok(())
}

/// `claude, codex, opencode, agy, grok` — the verb names, for the status note.
fn agents_note() -> String {
    crate::launch::agent_names().join(", ")
}

pub fn print_status(profile: Option<&str>, mounts: &crate::launch::MountOverrides) -> Result<()> {
    // Always print whatever we managed to detect, even on unsupported hosts.
    let host = match host::detect() {
        Ok(h) => h,
        Err(e) => {
            println!("host detection failed: {e:#}");
            return Ok(());
        }
    };

    println!("host:");
    println!("  uid:                {}", host.uid);
    println!("  gid:                {}", host.gid);
    println!("  username:           {}", host.username);
    println!("  home:               {}", host.home.display());
    println!(
        "  distro:             {} {}",
        host.distro_id, host.distro_codename
    );
    match &host.workspace_root {
        Some(w) => println!("  workspace root:     {}", w.display()),
        None => println!("  workspace root:     (not in a git repository)"),
    }
    if let Some(c) = &host.git_common_dir {
        if !c.starts_with(host.workspace_root.as_deref().unwrap_or(&host.cwd)) {
            println!("  git common dir:     {} (worktree)", c.display());
        }
    }
    println!("  cwd:                {}", host.cwd.display());
    println!("  term:               {}", host.term);
    match profile {
        Some(p) => println!("  profile:            {p}"),
        None => println!("  profile:            (default — standard auth locations)"),
    }

    if host.distro_id != "ubuntu" {
        println!();
        println!(
            "unsupported distro: {} (arbox supports ubuntu only)",
            host.distro_id
        );
        return Ok(());
    }

    println!("mounts (host -> container path):");
    let sel = crate::launch::status_selection(mounts);
    for m in crate::launch::mount_specs(&host, profile, &sel) {
        let mode = if m.read_only { "ro" } else { "rw" };
        let exists = m.src.exists();
        let suffix = match (exists, m.required) {
            (true, _) => "",
            (false, true) => "  [missing — required]",
            (false, false) => "  [missing — skipped]",
        };
        // Most mounts land at the same path on both sides; show the redirect
        // arrow only where src != dst (profile trees, XDG-relocated state).
        if m.src == m.dst {
            println!("  {} ({mode}){suffix}", m.src.display());
        } else {
            println!(
                "  {} -> {} ({mode}){suffix}",
                m.src.display(),
                m.dst.display()
            );
        }
    }

    println!("state mounts:");
    println!(
        "  each agent verb mounts only its own state ({});",
        agents_note()
    );
    for (name, credential) in crate::launch::tool_names() {
        println!("  `arbox {name}` mounts {name}'s config dir ({credential});");
    }
    println!("  `arbox graphify` mounts claude's state (graphify drives claude);");
    println!("  bash, run, playwright and deno mount none of it.");
    println!("  override on any verb with --mount-<name> / --no-mount-<name>.");
    for (name, line) in crate::launch::tool_summaries(&host, &sel) {
        println!("  {name} config: {line}");
    }
    println!("  (the mounts above list every agent's state — one launch mounts a subset.)");

    let t = tag(&host);
    println!("image:");
    if image_exists(&t)? {
        println!("  tag:    {t}");
        println!("  status: present");
    } else {
        println!("  tag:    {t}");
        println!("  status: not built — run `arbox update` (or any launch verb) to build it");
    }
    println!("network: host");
    println!("audio:   {}", crate::launch::detect_audio(&host).summary());
    println!("serial:  {}", crate::launch::detect_serial().summary());
    println!(
        "wayland: {}",
        crate::launch::detect_wayland(&host).summary()
    );
    let nvidia = crate::launch::probe_nvidia();
    println!(
        "gpu:     {}",
        crate::launch::detect_gpu(&nvidia).summary(&nvidia)
    );
    println!(
        "ssh:     {}",
        crate::launch::detect_ssh_agent(&host).summary()
    );
    println!("checks:  {}", crate::launch::check_runner_summary());
    Ok(())
}

#[cfg(test)]
mod build_input_tests {
    use super::*;

    #[test]
    fn image_fingerprint_changes_with_any_embedded_file() {
        let original = dockerfile_hash();
        for i in 0..BUILD_FILES.len() {
            let mut changed = BUILD_FILES;
            changed[i].1 = "modified";
            assert_ne!(original, build_files_hash(&changed), "{}", BUILD_FILES[i].0);
        }
        assert_eq!(original.len(), 8);
    }
}
