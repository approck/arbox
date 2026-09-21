/// Build inputs are embedded at compile time; host-specific values still
/// flow exclusively through `--build-arg`.
pub const DOCKERFILE: &str = include_str!("Dockerfile");

pub const BUILD_FILES: [(&str, &str); 2] = [
    ("Dockerfile", DOCKERFILE),
    ("codex-wayland.py", include_str!("codex-wayland.py")),
];
