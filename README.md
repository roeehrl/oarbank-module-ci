# oarbank-ci

Self-hosted CI for your git repositories, on the machines you already own. GitHub is optional.

`oarbank-ci` is an [Oarbank](https://docs.codonic.dev/oarbank/) module. Oarbank spreads jobs across your Macs and
Linux boxes, keeps them out of the way while people work, and sandboxes every job. This module turns that fleet into
a CI system:

- **Results are GitHub checks.** Every job is a check run on the commit with its log tail, compiler annotations and
  conclusion. No GitHub Actions minutes, no self-hosted runner fees, nothing to pay GitHub.
- **Or no GitHub at all.** List repositories on any git server (GitLab, Gitea, Forgejo, Bitbucket, plain SSH) in
  the setting `git_sources`. Oarbank finds new commits by itself, results stay in the Oarbank console, and **Run now**
  builds any branch on demand ([git sources](docs/git-sources.md)).
- **No inbound ports.** A watcher polls GitHub with conditional requests (unchanged answers are free against the
  rate limit). No webhooks, no public IP, no tunnel.
- **Three lanes.** `linux`: a fresh container per job from a signed image. `macos`: Xcode, SwiftPM and the iOS
  Simulator as a dedicated account on a Mac (needs Oarbank host sessions, see below). `vm`: a throwaway macOS VM
  per job, for GUI tests and anything that needs a clean machine.
- **One small file per repo.** `.oarbank/ci.toml` lists the jobs; shared setup comes from profiles (Rust, Rust for
  Apple platforms, Android, Node, Python, or your own).
- **Safe for public repositories.** Pull requests from forks and outside contributors wait for a maintainer's
  `/ci approve` on the exact commit. Public repositories get containers and VMs only, never a shared host account.
- **Built on Oarbank's scheduling.** Jobs go where their lane, cores and memory fit; a new push cancels the old
  commit's jobs; scheduled jobs (cron) run once per slot; nodes that sleep or die hand their jobs to another node.

```toml
# .oarbank/ci.toml
version = 1
branches = ["main"]
profiles = ["rust"]

[[job]]
name = "test"
lane = "linux"
run = "cargo test --locked"
timeout = "30m"

[[job]]
name = "ios"
lane = "macos"
xcode = ">=16"
simulator = "iPhone 16"
run = "xcodebuild test -scheme App -destination \"id=$OARBANK_CI_SIMULATOR_ID\""
```

## Get started

You need an Oarbank coordinator and at least one node ([install Oarbank](https://docs.codonic.dev/oarbank/get-started)).
Then, about ten minutes:

1. **Install the module** from the [latest release](https://github.com/roeehrl/oarbank-module-ci/releases):
   ```bash
   oarbank module install ci-0.4.6.mfb
   oarbank module approve ci@0.4.6
   oarbank module enable ci@0.4.6
   ```
2. **Create the GitHub App** (one browser click; the key is saved to a file only you can read):
   ```bash
   uvx --from git+https://github.com/roeehrl/oarbank-module-ci oarbank-ci-setup
   ```
   It prints the three commands that hand the App to the module, and the link that installs it on your repositories.
3. **Add `.oarbank/ci.toml`** to a repository and push. The checks appear on the commit.

Without GitHub, skip step 2. Set the secret `git_credentials` (`none` for public repositories) and list your
repositories in the setting `git_sources`:

```bash
printf none | oarbank secret set ci git_credentials
oarbank settings set git_sources '[{"name": "mylib", "url": "https://git.example.com/me/mylib.git"}]' --module ci
```

See [docs/git-sources.md](docs/git-sources.md).

The full walk-through, including the container runtime, image digests and checking that it works:
[docs/setup.md](docs/setup.md).

## Documentation

| | |
|---|---|
| [Setup](docs/setup.md) | Install, the GitHub App, settings, the first green check |
| [Git sources](docs/git-sources.md) | CI for repositories on any git server, or GitHub without the App |
| [Add a repository](docs/add-a-repo.md) | Write `.oarbank/ci.toml` for a repo, with examples per language |
| [Config reference](docs/config.md) | Every key of `.oarbank/ci.toml`, the profiles and the module settings |
| [Security](docs/security.md) | Who can run code on your machines, tokens, secrets, public repositories |
| [The vm lane](docs/vm-lane.md) | Building the golden macOS image and running jobs in throwaway VMs |
| [Design](docs/design.md) | How it works inside, failure handling, and why it is built this way |

## Status

`0.4.6`, experimental. Needs Oarbank core 2.14 or later. For core 2.12 and 2.13, use 0.3.7; for 2.10 and 2.11, use 0.1.0.

| Lane | Status |
|---|---|
| `linux` | Works with a container runtime on the node (Docker, Colima or Podman) and the module's open-network grant for containers approved. |
| `macos` | Runs in an Oarbank **host session**: a pooled account on the Mac, outside the module sandbox, which Xcode and the Simulator need. You create the pool and assign it per node ([setup](docs/setup.md#mac-nodes-the-macos-and-vm-lanes)). Headless builds and tests work. Tests that need a logged-in GUI (UI tests, screen capture) are not verified yet. |
| `vm` | Host session plus [Lume](https://github.com/trycua/cua/tree/main/libs/lume) and a golden image. **Unverified:** Apple's Virtualization framework may need an unlocked login keychain or GUI login that a pooled account doesn't have. See [vm-lane.md](docs/vm-lane.md). |

Images are built for `linux/arm64` (Apple Silicon and arm64 Linux). `linux/amd64` images are planned.

## Develop

```bash
uv sync --all-extras
uv run pytest -q                                   # unit, flow and runner tests (a local git origin, a fake GitHub)
uv run oarbank-sdk check oarbank-module.toml
uv run oarbank-sdk conform .                       # Oarbank's conformance kit
uv run oarbank-sdk bundle build . -o dist/ci.mfb
```

Layout: `oarbank_ci/` (watcher, planner, runner, executors, GitHub client, git sources, config parser), `bin/coordinator.py` and
`node/` (entry points), `schemas/`, `ui/pages/`, `images/` (the linux lane's Dockerfiles), `tests/`.

## License

Apache-2.0.
