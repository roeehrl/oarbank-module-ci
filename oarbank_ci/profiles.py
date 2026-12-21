"""Profiles: shared setup a repo picks by name in `.oarbank/ci.toml`, so each repo's file stays short.

A profile has:
- `image`: for the linux lane, the name of an image in the module's `images` setting;
- `setup`: shell run before the job's own command (same shell, so exports carry over);
- `env`: variables;
- `caches`: directories kept between jobs on the same node, each `{name, path}` (linux: a path in the container;
  macos and vm: a variable name the setup points at `$OARBANK_CI_CACHE/<name>`).

The built-in profiles below cover Rust, Rust for Apple platforms, Android, Node and Python. The owner can add or
override profiles in the module setting `profiles` (same shape), for example a company-wide setup.
"""
from __future__ import annotations

RUSTUP_FROM_TOOLCHAIN_FILE = (
    'if [ -f rust-toolchain.toml ] || [ -f rust-toolchain ]; then rustup show active-toolchain >/dev/null 2>&1 '
    '|| rustup toolchain install --profile minimal; rustup show active-toolchain; fi'
)

BUILTIN: dict[str, dict] = {
    "rust": {
        "image": "rust",
        "setup": RUSTUP_FROM_TOOLCHAIN_FILE,
        "env": {"CARGO_TERM_COLOR": "always", "CARGO_INCREMENTAL": "0"},
        "caches": [{"name": "cargo-registry", "path": "/usr/local/cargo/registry"},
                   {"name": "cargo-git", "path": "/usr/local/cargo/git"}],
        "host_setup": (
            'export RUSTUP_HOME="$OARBANK_CI_CACHE/rustup" CARGO_HOME="$OARBANK_CI_CACHE/cargo"; '
            'export PATH="$CARGO_HOME/bin:$PATH"; '
            'if ! command -v rustup >/dev/null; then curl -sSf https://sh.rustup.rs | '
            'sh -s -- -y --no-modify-path --profile minimal --default-toolchain none; fi; '
            # a repository without a toolchain file gets stable, chosen for this job only (RUSTUP_TOOLCHAIN): the
            # shared rustup home has no default, and setting one would change it for every other job on the node
            'if [ ! -f rust-toolchain.toml ] && [ ! -f rust-toolchain ] && [ -z "${RUSTUP_TOOLCHAIN:-}" ]; then '
            'export RUSTUP_TOOLCHAIN=stable; rustup toolchain list 2>/dev/null | grep -q "^stable" '
            '|| rustup toolchain install stable --profile minimal; fi; '
            + RUSTUP_FROM_TOOLCHAIN_FILE),
    },
    "rust-apple": {
        "extends": "rust",
        "env": {"OARBANK_CI_RUST_TARGETS": "aarch64-apple-darwin x86_64-apple-darwin aarch64-apple-ios "
                                           "aarch64-apple-ios-sim x86_64-apple-ios"},
        "host_setup": 'rustup target add $OARBANK_CI_RUST_TARGETS >/dev/null',
    },
    "android": {
        "image": "android",
        "env": {"ANDROID_HOME": "/opt/android-sdk", "ANDROID_SDK_ROOT": "/opt/android-sdk",
                "JAVA_HOME": "/opt/java-17", "GRADLE_OPTS": "-Dorg.gradle.daemon=false"},
        "caches": [{"name": "gradle", "path": "/root/.gradle/caches"},
                   {"name": "cargo-registry", "path": "/usr/local/cargo/registry"}],
        "setup": RUSTUP_FROM_TOOLCHAIN_FILE,
    },
    "node": {
        "image": "node",
        "caches": [{"name": "npm", "path": "/root/.npm"}],
        "host_setup": 'export npm_config_cache="$OARBANK_CI_CACHE/npm"',
    },
    "python": {
        "image": "python",
        "caches": [{"name": "uv", "path": "/root/.cache/uv"}],
        "host_setup": 'export UV_CACHE_DIR="$OARBANK_CI_CACHE/uv"',
    },
}


def resolve(names: list[str], custom: dict | None = None) -> dict:
    """Merge the named profiles (and what they extend) in order: later names win for `image` and `env`; `setup`
    and `caches` accumulate. Unknown names raise ValueError, naming them."""
    table = {**BUILTIN, **(custom or {})}
    out = {"image": None, "setup": [], "host_setup": [], "env": {}, "caches": []}
    missing = [n for n in names if n not in table]
    if missing:
        raise ValueError(f"unknown profile(s): {', '.join(missing)}")

    def apply(name: str, depth: int = 0):
        if depth > 8:
            raise ValueError(f"profile {name}: extends too deep")
        p = table[name]
        if p.get("extends"):
            if p["extends"] not in table:
                raise ValueError(f"profile {name} extends unknown {p['extends']}")
            apply(p["extends"], depth + 1)
        if p.get("image"):
            out["image"] = p["image"]
        for k in ("setup", "host_setup"):
            if p.get(k) and p[k] not in out[k]:
                out[k].append(p[k])
        out["env"].update(p.get("env") or {})
        for c in p.get("caches") or []:
            if c not in out["caches"]:
                out["caches"].append(c)

    for n in names:
        apply(n)
    return out
