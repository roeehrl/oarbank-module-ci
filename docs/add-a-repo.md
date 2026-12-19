# Add a repository

Three steps, once the module is set up ([setup.md](setup.md)):

1. **Install the App on the repository.** GitHub → Settings → Applications → your CI App → Configure → add the
   repository. If the module's `repos` setting is not empty, add the repository there too:
   `oarbank settings set repos owner/a,owner/b,owner/new --module ci` (the whole list).
2. **Commit `.oarbank/ci.toml`** on a branch and open a pull request. CI runs on that pull request with the new file,
   so you can iterate there.
3. **Merge.** Pushes to the branches in `branches` run CI from then on.

That's all: no runner to register, no workflow YAML, no secrets to copy into the repository.

**Not on GitHub?** Commit the same `.oarbank/ci.toml` to the default branch, then add the repository to the setting
`git_sources` ([git-sources.md](git-sources.md)). Everything on this page applies except pull requests and checks:
results show in the Oarbank console.

## Writing the file

Start from what you run locally before you push. Each `[[job]]` becomes one check. Keep jobs independent: they may
run on different machines at the same time.

Rules of thumb:

- Put real logic in scripts in the repository (`scripts/ci-test.sh`) and keep `run` short. The same script then works
  on your laptop.
- Pick the lane by what the job needs, not where it ran before: anything that runs on Linux goes to `linux` (fresh
  container, plenty of capacity). Only Xcode and Apple-platform work needs `macos`.
- Use a profile instead of installing toolchains in `run`; the profile also sets up the caches.
- Set `timeout` close to the real time with some headroom. A hung job holds a machine until it times out.

## Examples

### Rust library

```toml
version = 1
branches = ["main"]
profiles = ["rust"]

[[job]]
name = "test"
lane = "linux"
run = "cargo test --locked --all-features"
timeout = "30m"

[[job]]
name = "lint"
lane = "linux"
run = """
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
"""
timeout = "20m"
```

### Rust with Apple targets

```toml
version = 1
branches = ["main"]
profiles = ["rust-apple"]

[[job]]
name = "linux"
lane = "linux"
run = "cargo test --locked"

[[job]]
name = "apple"
lane = "macos"
xcode = ">=16"
run = "scripts/build-xcframework.sh && cargo test --locked --target aarch64-apple-darwin"
timeout = "45m"
```

### iOS app

```toml
version = 1
branches = ["main"]

[[job]]
name = "ios-tests"
lane = "macos"
xcode = "16.2"
simulator = "iPhone 16"
run = """
xcodebuild test -project App.xcodeproj -scheme App \
  -destination "id=$OARBANK_CI_SIMULATOR_ID" \
  -derivedDataPath "$OARBANK_CI_SRC/.build/dd" \
  CODE_SIGNING_ALLOWED=NO
"""
timeout = "40m"
```

Pull request builds should not sign: use `CODE_SIGNING_ALLOWED=NO`, or ad-hoc signing (`CODE_SIGN_IDENTITY=-`) for
targets that must be signed to launch. Signing identities are release material and do not belong in per-commit CI.

### Android

```toml
version = 1
branches = ["main"]
profiles = ["android"]

[[job]]
name = "android"
lane = "linux"
run = "./gradlew --no-daemon testDebugUnitTest lintDebug"
timeout = "45m"
mem_gb = 8
```

### Node and Python together

```toml
version = 1
branches = ["main"]

[[job]]
name = "web"
lane = "linux"
profiles = ["node"]
run = "corepack enable && pnpm install --frozen-lockfile && pnpm test"

[[job]]
name = "api"
lane = "linux"
profiles = ["python"]
run = "uv sync --locked && uv run pytest -q"
```

### A nightly job

```toml
[[job]]
name = "nightly-fuzz"
lane = "linux"
profiles = ["rust"]
schedule = "0 3 * * *"          # 03:00 UTC every day, on the newest commit of the first branch in `branches`
run = "cargo +nightly fuzz run parser -- -max_total_time=1800"
timeout = "45m"
```

### A deadline-sensitive test

```toml
[[job]]
name = "latency"
lane = "linux"
quiet = true                    # runs alone on its node; requeued instead of failing if the node gets busy
run = "cargo run --release --example latency_probe -- --max-p99-ms 5"
```

## Moving from GitHub Actions

| GitHub Actions | `.oarbank/ci.toml` |
|---|---|
| `on: push: branches: [main]` | `branches = ["main"]` |
| `on: pull_request` | on by default (`pull_requests = true`) |
| `on: schedule: - cron:` | `schedule = "…"` on the job |
| `runs-on: ubuntu-latest` | `lane = "linux"` |
| `runs-on: macos-latest` | `lane = "macos"` |
| `actions/checkout` | automatic (with submodules) |
| `actions/setup-node`, `dtolnay/rust-toolchain`, `actions/cache` | a profile |
| `timeout-minutes: 30` | `timeout = "30m"` |
| `env:` | `env = { … }` |
| Marketplace actions | not supported: call the tool from `run` |
| `secrets.*` | not given to per-commit jobs (see [security.md](security.md)) |
| A matrix | one `[[job]]` per combination |

You can keep a GitHub Actions workflow next to `.oarbank/ci.toml`, for example to run public pull requests from forks
on GitHub's free hosted runners while your machines run everything else.

## Making a check required

GitHub can require checks before merging (branch protection or rulesets). The check names are the job names. GitHub
offers this on public repositories and on paid plans for private ones; on the free plan, private repositories show
the checks but cannot require them.

## Removing a repository

Delete `.oarbank/ci.toml` (no new checks are created from then on), or remove the repository from the App's
installation, or from the `repos` setting. A git source: remove it from `git_sources`. Its schedules stop with it.
