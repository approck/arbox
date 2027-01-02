# check=skip=InvalidDefaultArgInFrom
# (^ MUST be line 1: BuildKit parser directives stop at the first comment-or-
# blank-or-instruction. The InvalidDefaultArgInFrom lint complains that
# HOST_DISTRO_CODENAME has no default; that's intentional — every host-
# specific value is required, so a missing build arg fails loudly instead of
# silently substituting a default.)
#
# arbox sandbox image. Built per-host (codename + uid) by `arbox update`.
#
# Multi-stage BuildKit layout:
#   - `fetch-base` installs only curl/xz/unzip/libatomic1 so every independent
#     toolchain stage (`stage-node`, `stage-uv`, `stage-deno`, `stage-bun`,
#     `stage-gh`, and downstream `stage-playwright`, `stage-pnpm`,
#     `stage-wrangler`) runs in parallel with the final stage's apt install.
#   - BuildKit cache mounts (`--mount=type=cache`) retain apt `.deb`s, npm
#     tarballs, and uv wheels across rebuilds without committing caches into
#     the image layers.
#   - In `final`, the ~700 MB `/opt/ms-playwright` copy sits above the
#     smaller toolchain copies and the `AGENT_REFRESH` cache-bust barrier so
#     bumping a tool or running `arbox update` leaves the browsers cached.

ARG HOST_DISTRO_CODENAME

# =============================================================================
# Fetch base: minimal tools to download and unpack pinned toolchains.
# =============================================================================
FROM ubuntu:${HOST_DISTRO_CODENAME} AS fetch-base
ARG HOST_DISTRO_CODENAME
ENV DEBIAN_FRONTEND=noninteractive

# Ubuntu's base image ships /etc/apt/apt.conf.d/docker-clean, which deletes
# .deb files after install. Removing it lets BuildKit's apt cache mount retain
# downloaded packages across rebuilds.
RUN rm -f /etc/apt/apt.conf.d/docker-clean \
 && echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache
RUN --mount=type=cache,id=apt-cache-${HOST_DISTRO_CODENAME},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${HOST_DISTRO_CODENAME},target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl xz-utils unzip libatomic1

# =============================================================================
# Parallel toolchain stages
# =============================================================================

# Node.js (LTS, pinned). Same versioned-tarball pattern as uv/deno/bun: no
# `curl | sh` against a moving install script. 22.x or newer is required —
# @openai/codex's npm package rejects anything older.
FROM fetch-base AS stage-node
ARG TARGETARCH
ARG NODE_VERSION=26.15.1
RUN ARCH=$(case "${TARGETARCH}" in \
        amd64) echo x64 ;; \
        arm64) echo arm64 ;; \
        *)     echo "" ;; \
    esac) \
 && [ -n "${ARCH}" ] || { echo "arbox: unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1; } \
 && mkdir -p /out/usr/local \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${ARCH}.tar.xz" \
      -o /tmp/node.tar.xz \
 && tar -xJf /tmp/node.tar.xz -C /out/usr/local --strip-components=1 \
 && rm -f /tmp/node.tar.xz

# Shared Node runtime base for the npm-installed toolchain stages below so
# playwright, pnpm, and wrangler all install in parallel.
FROM fetch-base AS stage-node-env
COPY --from=stage-node /out/usr/local/ /usr/local/

# Playwright (pinned) plus its bundled Chromium and Firefox baked into
# /opt/ms-playwright. WebKit deliberately skipped — its system library list is
# larger and changes more often. Installing into --prefix /opt/playwright
# isolates its files so COPY into /usr/local merges cleanly with Node.
FROM stage-node-env AS stage-playwright
ARG PLAYWRIGHT_VERSION=1.66.1
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN --mount=type=cache,target=/root/.npm \
    npm install -g --prefix /opt/playwright \
      "playwright@${PLAYWRIGHT_VERSION}" \
      "@playwright/test@${PLAYWRIGHT_VERSION}" \
 && /opt/playwright/bin/playwright install chromium firefox \
 && chmod -R a+rX /opt/ms-playwright

# pnpm, for repos whose lockfile is pnpm-lock.yaml. Installed as a plain
# global npm package rather than through corepack: corepack downloads the
# real package manager on first use and is no longer distributed with Node 25+.
FROM stage-node-env AS stage-pnpm
ARG PNPM_VERSION=12.31.0
RUN --mount=type=cache,target=/root/.npm \
    npm install -g --prefix /out "pnpm@${PNPM_VERSION}"

# wrangler (Cloudflare Workers CLI). `wrangler dev` binds 8787 (worker) and
# 9229 (inspector), and `wrangler login` binds 8976 for its OAuth callback —
# all reachable from the host browser because arbox runs with `--network host`.
# No Cloudflare credential is present except under `arbox wrangler` (or
# `--mount-wrangler`).
FROM stage-node-env AS stage-wrangler
ARG WRANGLER_VERSION=4.177.0
RUN --mount=type=cache,target=/root/.npm \
    npm install -g --prefix /out "wrangler@${WRANGLER_VERSION}"

# uv (Python package + project manager). Versioned tarball direct from GitHub
# releases — no `curl | sh` against a moving install script.
FROM fetch-base AS stage-uv
ARG TARGETARCH
ARG UV_VERSION=0.14.0
RUN ARCH=$(case "${TARGETARCH}" in \
        amd64) echo x86_64-unknown-linux-gnu ;; \
        arm64) echo aarch64-unknown-linux-gnu ;; \
        *)     echo "" ;; \
    esac) \
 && [ -n "${ARCH}" ] || { echo "arbox: unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1; } \
 && curl -fsSL "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${ARCH}.tar.gz" \
      -o /tmp/uv.tar.gz \
 && tar -xzf /tmp/uv.tar.gz -C /tmp \
 && install -d /out/usr/local/bin \
 && install -m 0755 "/tmp/uv-${ARCH}/uv"  /out/usr/local/bin/uv \
 && install -m 0755 "/tmp/uv-${ARCH}/uvx" /out/usr/local/bin/uvx \
 && rm -rf /tmp/uv.tar.gz "/tmp/uv-${ARCH}"

# deno (JS/TS runtime + script runner). Versioned binary from GitHub releases.
FROM fetch-base AS stage-deno
ARG TARGETARCH
ARG DENO_VERSION=2.9.10
RUN ARCH=$(case "${TARGETARCH}" in \
        amd64) echo x86_64-unknown-linux-gnu ;; \
        arm64) echo aarch64-unknown-linux-gnu ;; \
        *)     echo "" ;; \
    esac) \
 && [ -n "${ARCH}" ] || { echo "arbox: unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1; } \
 && curl -fsSL "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${ARCH}.zip" \
      -o /tmp/deno.zip \
 && unzip -q /tmp/deno.zip -d /tmp \
 && install -d /out/usr/local/bin \
 && install -m 0755 /tmp/deno /out/usr/local/bin/deno \
 && rm -f /tmp/deno.zip /tmp/deno

# bun (JS runtime + npm-compatible package manager, `bun install` / `bunx`).
# NOTE: the plain linux-x64 build requires an AVX2-capable CPU; on older
# hardware swap the asset name for `bun-linux-x64-baseline.zip`.
FROM fetch-base AS stage-bun
ARG TARGETARCH
ARG BUN_VERSION=1.5.0
RUN ARCH=$(case "${TARGETARCH}" in \
        amd64) echo linux-x64 ;; \
        arm64) echo linux-aarch64 ;; \
        *)     echo "" ;; \
    esac) \
 && [ -n "${ARCH}" ] || { echo "arbox: unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1; } \
 && curl -fsSL "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/bun-${ARCH}.zip" \
      -o /tmp/bun.zip \
 && unzip -q /tmp/bun.zip -d /tmp \
 && install -d /out/usr/local/bin \
 && install -m 0755 "/tmp/bun-${ARCH}/bun" /out/usr/local/bin/bun \
 && ln -s bun /out/usr/local/bin/bunx \
 && rm -rf /tmp/bun.zip "/tmp/bun-${ARCH}"

# gh (GitHub CLI). Versioned tarball from GitHub releases.
# The /usr/bin/gh link is for `gh auth setup-git`: it writes an absolute path
# (`!/usr/bin/gh auth git-credential` for apt-installed host gh) into
# ~/.gitconfig, which is mounted in. Without the link HTTPS pushes fail with
# `/usr/bin/gh: not found`.
FROM fetch-base AS stage-gh
ARG TARGETARCH
ARG GH_VERSION=2.108.0
RUN ARCH=$(case "${TARGETARCH}" in \
        amd64) echo amd64 ;; \
        arm64) echo arm64 ;; \
        *)     echo "" ;; \
    esac) \
 && [ -n "${ARCH}" ] || { echo "arbox: unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1; } \
 && curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${ARCH}.tar.gz" \
      -o /tmp/gh.tar.gz \
 && tar -xzf /tmp/gh.tar.gz -C /tmp \
 && install -d /out/usr/local/bin \
 && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_${ARCH}/bin/gh" /out/usr/local/bin/gh \
 && rm -rf /tmp/gh.tar.gz "/tmp/gh_${GH_VERSION}_linux_${ARCH}"

# =============================================================================
# Final image
# =============================================================================
FROM ubuntu:${HOST_DISTRO_CODENAME} AS final

ARG HOST_DISTRO_CODENAME
ARG HOST_UID
ARG HOST_GID
ARG HOST_USER
ARG HOST_HOME

ENV DEBIAN_FRONTEND=noninteractive

# System packages, grouped by purpose. Because the Playwright browsers and all
# pinned toolchains build in parallel stages above, this apt layer is completely
# independent of NODE_VERSION / PLAYWRIGHT_VERSION bumps.
#   - Base & Node/Playwright browser runtime closure: ca-certificates, curl,
#     xz-utils, libatomic1 (Node 26+ links libatomic.so.1), and Chromium's and
#     Firefox's shared-library closure.
#   - C/C++ build drivers + linkers: build-essential pkg-config clang
#     libclang-dev cmake mold ninja-build, plus just.
#   - System libraries most non-trivial Rust crates link against: openssl,
#     sqlite, postgres, zlib, lzma, protobuf-compiler.
#   - Database CLI clients: psql, redis-cli, mysql, sqlite3.
#   - gdb, strace and lsof for debugging.
#   - Embedded / serial userspace: libudev-dev, dfu-util, picocom. Device nodes
#     come in at runtime only under `arbox --serial`.
#   - Audio userspace: sox + libsox-fmt-all, alsa-utils, pulseaudio-utils,
#     libasound2-plugins, libasound2-dev, libpulse-dev. Devices/socket come in
#     at runtime only under `arbox --audio` / `--voice`.
#   - GUI userspace for Wayland windows (default-on, `--no-mount-wayland`
#     withholds): Wayland client libs, libdecor-0-0, Mesa GL + Vulkan including
#     software rasterizers (llvmpipe/lavapipe), fontconfig, adwaita-icon-theme,
#     libdbus-1-3, GTK 4 + libadwaita dev headers, libxkbcommon-x11-dev,
#     mesa-utils, vulkan-tools. No X11 server libs.
#   - Fonts shared by browser pages and GUI windows: Noto, DejaVu, Liberation,
#     Noto Color Emoji, Roboto.
#   - openssh-client for `arbox --ssh-agent` (no keys in the image).
#   - Agent ergonomics: git, git-lfs, git-delta, vim, nano, less, sudo, jq,
#     unzip, zip, zstd, file, xxd, poppler-utils, gettext-base, bc, ripgrep,
#     fd-find, bat, tree, tmux, shellcheck, shfmt, network tools, wl-clipboard,
#     python3.
RUN rm -f /etc/apt/apt.conf.d/docker-clean \
 && echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache
RUN --mount=type=cache,id=apt-cache-${HOST_DISTRO_CODENAME},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${HOST_DISTRO_CODENAME},target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl xz-utils libatomic1 \
      libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libxkbcommon0 \
      libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
      libpango-1.0-0 libcairo2 libasound2t64 libatspi2.0-0 libxshmfence1 \
      build-essential pkg-config clang libclang-dev cmake mold ninja-build \
      just \
      libssl-dev libsqlite3-dev libpq-dev zlib1g-dev liblzma-dev \
      protobuf-compiler \
      postgresql-client redis-tools default-mysql-client sqlite3 \
      gdb strace lsof \
      libudev-dev dfu-util picocom \
      git git-lfs git-delta openssh-client \
      vim nano less sudo jq unzip zip zstd file xxd poppler-utils \
      gettext-base bc \
      ripgrep fd-find bat tree tmux shellcheck shfmt \
      dnsutils iputils-ping iproute2 netcat-openbsd wget rsync \
      wl-clipboard \
      sox libsox-fmt-all alsa-utils pulseaudio-utils libasound2-plugins \
      libasound2-dev libpulse-dev \
      libwayland-cursor0 libwayland-egl1 libdecor-0-0 \
      libegl1 libgles2 libgl1 libgl1-mesa-dri \
      libvulkan1 mesa-vulkan-drivers \
      fontconfig adwaita-icon-theme libdbus-1-3 \
      fonts-noto-core fonts-dejavu-core fonts-liberation \
      fonts-noto-color-emoji fonts-roboto \
      libgtk-4-dev libadwaita-1-dev libxkbcommon-x11-dev \
      mesa-utils vulkan-tools \
      python3 python3-venv python3-pip

# Debian/Ubuntu rename `fd` -> `fdfind` and `bat` -> `batcat` to avoid name
# collisions with other packages. Symlink them back to the names everyone
# (and every agent) actually uses, and link `/usr/bin/gh` -> `/usr/local/bin/gh`
# for `gh auth setup-git` credential helpers written into ~/.gitconfig.
RUN ln -s /usr/bin/fdfind /usr/local/bin/fd \
 && ln -s /usr/bin/batcat /usr/local/bin/bat \
 && ln -s /usr/local/bin/gh /usr/bin/gh

# Route ALSA's "default" device through PulseAudio, so callers that only speak
# ALSA (aplay/arecord, chromium) reach the sound-server socket `arbox --audio`
# mounts — the common case, since that socket needs no /dev/snd passthrough at
# all. `fallback "sysdefault"` keeps hardware-only boxes working too.
RUN install -d /etc/alsa/conf.d \
 && printf '%s\n' \
      'pcm.!default {' \
      '    type pulse' \
      '    fallback "sysdefault"' \
      '}' \
      'ctl.!default {' \
      '    type pulse' \
      '    fallback "sysdefault"' \
      '}' \
    > /etc/alsa/conf.d/99-arbox-pulse.conf

# Playwright browsers (~700 MB) sit above the smaller toolchains and the
# `AGENT_REFRESH` barrier so bumping uv/deno/bun/pnpm/wrangler/gh/graphify or
# running `arbox update` leaves this layer untouched.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
COPY --from=stage-playwright /opt/ms-playwright /opt/ms-playwright

# Rust toolchain: baked into the image for Windows/macOS hosts (BAKE_RUSTUP),
# or mounted from the host for native Linux hosts, where this RUN is a cheap
# no-op. Lives ABOVE the agent cache-bust barrier so it stays cached across
# `arbox update` runs.
ARG WINDOWS_HOST=false
ARG BAKE_RUSTUP=false
ARG CARGO_HOME=/root/.cargo
ARG RUSTUP_HOME=/root/.rustup
ENV CARGO_HOME=${CARGO_HOME}
ENV RUSTUP_HOME=${RUSTUP_HOME}
RUN if [ "${BAKE_RUSTUP}" = "true" ]; then \
      curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable && \
      chmod -R 777 "${CARGO_HOME}" "${RUSTUP_HOME}"; \
    fi

# Copy the pinned toolchains built in parallel above.
COPY --from=stage-node /out/usr/local/ /usr/local/
COPY --from=stage-playwright /opt/playwright/ /usr/local/
COPY --from=stage-uv /out/usr/local/bin/ /usr/local/bin/
COPY --from=stage-deno /out/usr/local/bin/ /usr/local/bin/
COPY --from=stage-bun /out/usr/local/bin/ /usr/local/bin/
COPY --from=stage-pnpm /out/ /usr/local/
COPY --from=stage-wrangler /out/ /usr/local/
COPY --from=stage-gh /out/usr/local/bin/ /usr/local/bin/

# graphify (code -> knowledge graph, plus a Claude Code skill that queries
# it), pinned from PyPI, where the package is `graphifyy`. Installed as a uv
# tool with every uv dir outside /root so the mirrored host user can read and
# run both the venv and entry point. Runs in `final` so the venv links against
# this exact python3.
ARG GRAPHIFY_VERSION=0.9.140
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    uv tool install "graphifyy==${GRAPHIFY_VERSION}"

# Cache-bust barrier for the five agent layers below. `arbox update` passes a
# fresh value here (a unix timestamp) as a --build-arg, which invalidates this
# layer and therefore every layer after it — the claude/codex/opencode/agy/grok
# installs re-run and pull their latest published versions, while every
# expensive layer ABOVE this point stays cached. The default 0 keeps ordinary
# cached builds unaffected: the agents only move when you run `arbox update`.
# This barrier MUST stay below the last expensive layer and above the first
# agent install.
ARG AGENT_REFRESH=0
RUN echo "arbox agent refresh token: ${AGENT_REFRESH}" >/dev/null

# Coding agents — baked into /usr/local/bin inside the image, NOT mounted from
# the host. Only each agent's state directory (~/.claude + ~/.claude.json,
# ~/.codex, ~/.config/opencode + ~/.local/share/opencode, ~/.gemini +
# ~/.config/antigravity, ~/.grok) is bind-mounted at runtime.
#
# All five stay at latest on purpose so `arbox update` always pulls the
# newest published release.

# claude + codex + opencode via npm (official distribution channels; the
# @opencode/cli package is OpenCode v2 and resolves the right platform binary
# through its optionalDependencies). agy and grok via their respective
# install.sh scripts, run with a staged HOME so their self-update / download
# caches don't pollute /root.
ARG CLAUDE_CODE_VERSION=latest
RUN --mount=type=cache,target=/root/.npm \
    npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"

ARG CODEX_VERSION=latest
RUN --mount=type=cache,target=/root/.npm \
    npm install -g "@openai/codex@${CODEX_VERSION}"

ARG OPENCODE_VERSION=latest
RUN --mount=type=cache,target=/root/.npm \
    npm install -g "@opencode/cli@${OPENCODE_VERSION}"

# Antigravity CLI (`agy`). The install.sh accepts `--dir` for a custom
# install location; we stage the script's transient files under a temp HOME
# and drop the binary at /usr/local/bin/agy.
RUN HOME=/tmp/agy-stage mkdir -p /tmp/agy-stage \
 && curl -fsSL https://antigravity.google/cli/install.sh -o /tmp/agy-install.sh \
 && HOME=/tmp/agy-stage bash /tmp/agy-install.sh --dir /usr/local/bin \
 && rm -rf /tmp/agy-stage /tmp/agy-install.sh

# Grok Build CLI (`grok`). Grok Build 2.x ships only through the unified
# installer; the old https://x.ai/cli/install.sh still resolves the 1.x
# stable channel. We resolve the link chain and install the real file as a
# root-owned /usr/local/bin/grok so an in-container `grok update` cannot
# replace it and `arbox update` stays the only way the baked version moves.
RUN mkdir -p /tmp/grok-stage \
 && curl -fsSL https://x.ai/cli/unified/install.sh -o /tmp/grok-install.sh \
 && HOME=/tmp/grok-stage bash /tmp/grok-install.sh \
 && install -m 0755 "$(readlink -f /tmp/grok-stage/.grok/bin/grok)" /usr/local/bin/grok \
 && rm -rf /tmp/grok-stage /tmp/grok-install.sh

# Mirror the host user/group exactly.
# Most ubuntu:<codename> base images ship a default user at uid 1000;
# rename that entry instead of failing on conflict. Renaming by GID/UID also
# covers macOS hosts, whose default uid/gid (501/20) collide with the base
# image's own `ubuntu` user and `dialout` group.
# Skipped for windows (no matching host user exists to mirror).
RUN if [ "${WINDOWS_HOST}" = "false" ]; then \
      if getent group ${HOST_USER} >/dev/null \
         && [ "$(getent group ${HOST_USER} | cut -d: -f3)" != "${HOST_GID}" ]; then \
          groupmod -n ${HOST_USER}-arbox-old ${HOST_USER}; \
      fi && \
      if getent group ${HOST_GID} >/dev/null; then \
          groupmod -n ${HOST_USER} $(getent group ${HOST_GID} | cut -d: -f1); \
      else \
          groupadd -g ${HOST_GID} ${HOST_USER}; \
      fi && \
      if getent passwd ${HOST_USER} >/dev/null \
         && [ "$(getent passwd ${HOST_USER} | cut -d: -f3)" != "${HOST_UID}" ]; then \
          usermod -l ${HOST_USER}-arbox-old ${HOST_USER}; \
      fi && \
      if getent passwd ${HOST_UID} >/dev/null; then \
          usermod -l ${HOST_USER} -d ${HOST_HOME} -m -g ${HOST_GID} \
            $(getent passwd ${HOST_UID} | cut -d: -f1); \
      else \
          useradd -u ${HOST_UID} -g ${HOST_GID} -d ${HOST_HOME} -m -s /bin/bash ${HOST_USER}; \
      fi && \
      echo "${HOST_USER} ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/${HOST_USER} && \
      chmod 440 /etc/sudoers.d/${HOST_USER}; \
    fi

# Pre-create HOME and the standard XDG dirs, user-owned, on EVERY platform
# (containers run as --user ${HOST_UID}:${HOST_GID} regardless of host OS), so
# missing bind-mount parents aren't created root-owned by Docker and unmounted
# sibling XDG dirs (~/.local/state, ~/.cache) remain writable.
RUN install -d -o ${HOST_UID} -g ${HOST_GID} \
      ${HOST_HOME} \
      ${HOST_HOME}/.config \
      ${HOST_HOME}/.cache \
      ${HOST_HOME}/.local \
      ${HOST_HOME}/.local/share \
      ${HOST_HOME}/.local/state

# Set up PATH: include both container-installed (Windows/macOS) and
# host-mounted (Linux) paths. /usr/local/bin MUST precede ~/.local/bin so
# baked agents win over any host-installed copies, while ~/.cargo/bin stays
# first for rustup shims. /root/.cargo/bin is deliberately absent (/root is
# mode 0700).
ENV PATH=/usr/local/cargo/bin:${HOST_HOME}/.cargo/bin:/usr/local/bin:${HOST_HOME}/.local/bin:/usr/bin:/bin

# Marker so the host-side `arbox` binary refuses to run inside its own
# container (where there's no `docker` to talk to anyway).
ENV ARBOX_INSIDE=1

# Stop Claude Code's background autoupdater AND its install-integrity checks
# inside the sandbox. The agents are baked into the image and bumped with
# `arbox update`.
ENV DISABLE_AUTOUPDATER=1
ENV DISABLE_INSTALLATION_CHECKS=1

# Bypass mode still asks before an `rm` it judges dangerous. The container and
# its mount list are the sandbox, so the prompt is off.
ENV CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1

# Same posture for opencode: its version is baked into the image and bumped
# via `arbox update`, so its self-updater must not run in here.
ENV OPENCODE_DISABLE_AUTOUPDATE=true

# Codex's native Wayland clipboard backend needs data-control protocols that
# GNOME does not expose. The wrapper proxies Codex's pty and uses the existing
# wl-paste tool for interactive image/text paste. Keep this below the agent
# installs so wrapper-only edits reuse all downloaded tools and agents.
COPY codex-wayland.py /usr/local/libexec/arbox-codex.py

USER ${HOST_USER}
WORKDIR ${HOST_HOME}
CMD ["/bin/bash", "-l"]
