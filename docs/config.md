# Configuration reference

Two places hold configuration:

- **`.oarbank/ci.toml`** in each repository: which jobs run, on which lane, with what command. It is read at the
  commit being tested, so a pull request can change its own CI.
- **The module's settings** in Oarbank: the GitHub App, which repositories, images, your own profiles, lane defaults.
  They apply to the whole fleet and change only through `oarbank settings set … --module ci` or the console.

## `.oarbank/ci.toml`

```toml
version = 1                          # required; always 1 for now
branches = ["main", "release/*"]     # pushes to these run CI (globs: * and ?)
pull_requests = true                 # open pull requests run CI (default true)
profiles = ["rust"]                  # shared setup for every job (see Profiles)
env = { RUST_BACKTRACE = "1" }       # variables for every job

[[job]]
name = "test"                        # the check's name on GitHub
lane = "linux"
run = "cargo test --locked"
timeout = "40m"
```

The parser is strict: an unknown key, a wrong type or a bad value is an error, and the commit gets one failing check
named `config` that lists every problem with its path (`job[2].timeout: a duration such as 90, "45m" or "2h"`). It
never guesses what you meant.

### Top level

| Key | Type | Default | Meaning |
|---|---|---|---|
| `version` | integer | (required) | `1` |
| `branches` | list of globs | `[]` | Branches whose pushes run CI. Empty: no push runs (pull requests still do). For a git source, the default branch always runs, and the source's own `branches` setting takes precedence. |
| `pull_requests` | boolean | `true` | Whether open pull requests run CI. In public repositories, see [security.md](security.md). Ignored for git sources (no pull requests). |
| `profiles` | list of names | `[]` | Profiles for every job; a job's own `profiles` come after these. |
| `env` | table | `{}` | Variables for every job. Names are `UPPER_CASE`; `OARBANK_*`, `PATH`, `HOME` and `GITHUB_TOKEN` are reserved. |
| `[[job]]` | array of tables | (at least one) | Up to 64 jobs. |

### `[[job]]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | (required) | The check's name. Lowercase letters, digits, `.`, `_`, `-`; at most 64; unique; `config` is reserved. |
| `lane` | `linux`, `macos`, `vm` | (required) | Where it runs (see Lanes). |
| `run` | string | (required) | The command, run by `bash` with `-e -o pipefail` in the checkout. Several lines are fine. |
| `guest_run` | string | none | `macos` only: a second command, run after `run` succeeds, in a fresh macOS virtual machine with a logged-in desktop. For Mac tests that launch an app, and UI tests ([below](#tests-that-need-a-desktop-guest_run)). |
| `timeout` | duration | `"60m"` | `90`, `"45m"`, `"2h"`; at most 6 h (110 minutes with `guest_run`, which it covers too). On timeout the job is stopped and the check concludes `timed_out`. |
| `on` | list | `["pull_request", "push", "manual"]` | Events that run the job. Also `schedule`. A job with `schedule` defaults to `["schedule"]`. |
| `schedule` | cron | none | Five fields, UTC: minute hour day-of-month month day-of-week; names (`mon`, `jan`) allowed. Runs once per matching minute on the newest commit of the first branch in `branches`. Missed slots are not caught up. |
| `profiles` | list | `[]` | Profiles for this job, after the top-level ones. |
| `env` | table | `{}` | Variables for this job, over the top-level ones. |
| `image` | string | the profiles' | `linux` only: an image name from the `images` setting (`base`, `rust`, `android`, `node`, `python`, or yours). |
| `xcode` | string | any | `macos`/`vm`: the Xcode the job needs: `"16.2"` (that version, any patch), `">=16, <17"`. A node with another Xcode fails the job with a message that says which it has. |
| `simulator` | string | none | `macos`: a device type (`"iPhone 16"`, `"iPad Pro 13-inch (M4)"`). The job gets a fresh simulator of that type, booted, in `$OARBANK_CI_SIMULATOR_ID`; it is deleted afterwards. With `guest_run`, the simulator is in the guest, and only `guest_run` sees it. |
| `quiet` | boolean | `false` | For tests with real-time deadlines (`linux` and `macos`, at most 25 minutes). The job runs to completion at full speed or not at all: Oarbank starts it only where host protection limits nothing, never slows it while it runs, and if protection has to act (someone started working on the machine) stops it and runs it again elsewhere instead of letting it fail on a missed deadline. It also reserves `quiet_cpu` cores and runs one at a time per node, so other CI jobs don't share its machine. |
| `cpu` | number | lane default | Cores the job reserves (0.5–64). On Oarbank core before 2.13.2, `macos` and `vm` jobs reserve their lane default (4 cores; 8 GB, or 10 GB for `vm`) whatever this says. |
| `mem_gb` | number | lane default | Memory the job reserves, in GB (0.25–256). Same limit as `cpu` for `macos` and `vm` jobs. |
| `submodules` | boolean | `true` | Accepted for forward compatibility; submodules are currently always checked out. |

### Lanes

| Lane | Runs | Good for |
|---|---|---|
| `linux` | A fresh container per job from a signed, digest-pinned image, through Oarbank's container broker. Caches (cargo, npm, gradle, uv) persist per node. | Rust, Android, Node, Python, anything Linux |
| `macos` | A host session: a dedicated non-admin account on a Mac, with its own launchd user domain, a fresh home and workspace. | Xcode, SwiftPM, the iOS Simulator, macOS-only Rust targets |
| `vm` | A throwaway macOS VM cloned from a golden image ([vm-lane.md](vm-lane.md)), deleted after the job. | GUI and screen-capture tests, anything that needs a clean or signed-in machine |

### Tests that need a desktop: `guest_run`

A `macos` job runs as an account that never logs in, so these fail or hang there: `xcodebuild test` for a Mac
destination, Mac tests that launch their app, Mac UI tests, and tests that read the display or post key events.
Unit tests on a booted simulator work in `run`.

Build in `run`, then test in `guest_run`:

```toml
[[job]]
name = "ui"
lane = "macos"
xcode = ">=27.1"
simulator = "iPad Pro 13-inch (M5)"      # made in the guest
timeout = "60m"
run = """
xcodebuild build-for-testing -scheme AppUITests -destination "generic/platform=iOS Simulator" -derivedDataPath build
"""
guest_run = """
xcodebuild test-without-building -xctestrun build/Build/Products/AppUITests_*.xctestrun \\
  -destination "platform=iOS Simulator,id=$OARBANK_CI_SIMULATOR_ID"
"""
```

- The guest starts with a copy of the job's checkout, build products included. It has the Xcode and simulator runtimes
  of its image, not the node's, and none of the node's caches or Homebrew tools. Profiles don't apply there.
- The copy includes everything in the checkout, so delete large intermediates at the end of `run`, or keep derived data
  in `$OARBANK_CI_CACHE` and copy only the products.
- Nothing comes back from the guest except its output, which goes into the job's log, and its exit code.
- `timeout` covers both commands. If `run` fails, `guest_run` doesn't start.
- The job reserves 6 cores and 10 GB (an 8 GB guest), whatever `cpu` and `mem_gb` say. A Mac runs at most two at once.
- A virtual machine can't be paused. Such a job starts only when host protection isn't limiting the Mac, and if
  someone needs the machine, it is stopped and starts over later. Keep it short, and keep other work in another job.

### What a job sees

The working directory is the checkout of the commit (submodules included). Variables:

| Variable | Value |
|---|---|
| `CI`, `OARBANK_CI` | `true`, `1` |
| `OARBANK_CI_REPO` | `owner/name` |
| `OARBANK_CI_SHA` | The commit |
| `OARBANK_CI_REF` | The branch (a pull request's head branch) |
| `OARBANK_CI_EVENT` | `pull_request`, `push`, `schedule` or `manual` |
| `OARBANK_CI_PR` | The pull request number, or empty |
| `OARBANK_CI_JOB`, `OARBANK_CI_JOB_ID` | The job's name; an id unique to this attempt |
| `OARBANK_CI_SRC` | The checkout |
| `OARBANK_CI_CACHE` | A per-node cache directory kept between jobs (`macos`) |
| `OARBANK_CI_SIMULATOR_ID` | The job's simulator, when `simulator` is set |

A job never gets a GitHub token, the App's key or any other secret. Its log is scrubbed of tokens before it goes to
GitHub.

### The check on GitHub

While a job runs, its check shows the last lines of the log, refreshed every 30 seconds. When it ends:

| Outcome | Conclusion |
|---|---|
| Exit 0 | `success` |
| Any other exit | `failure`, with the log tail and annotations for errors the module recognizes (rustc and cargo, clang and swiftc, XCTest, Kotlin and Gradle) |
| Timeout | `timed_out` |
| A newer commit on the same branch or pull request | `cancelled` ("superseded by …") |
| The node failed (slept, lost its runtime) | The check goes back to `queued` and Oarbank runs the job on another node |

## Profiles

A profile is shared setup that a repository picks by name. Built in:

| Profile | Image (`linux`) | Setup | Caches |
|---|---|---|---|
| `rust` | `rust` | Installs the toolchain `rust-toolchain.toml` asks for (on `macos`, stable as the node's default toolchain; toolchain files still decide). On `macos`, installs rustup into the node cache first. `CARGO_TERM_COLOR=always`, `CARGO_INCREMENTAL=0`. | cargo registry and git |
| `rust-apple` | (extends `rust`) | Adds the macOS and iOS targets (`aarch64-apple-darwin`, `x86_64-apple-darwin`, `aarch64-apple-ios`, `aarch64-apple-ios-sim`, `x86_64-apple-ios`). | |
| `android` | `android` | JDK 17, Android SDK and NDK; Rust with the Android targets. | gradle, cargo registry |
| `node` | `node` | Node LTS with corepack (pnpm, yarn). | npm |
| `python` | `python` | uv, which installs the Python the project asks for. | uv |

Add your own, or override a built-in one, in the `profiles` setting. A profile has `image`, `setup` (shell run before
the job in containers), `host_setup` (the same on `macos` and `vm`), `env`, `caches` (`[{name, path}]`) and
`extends`:

```bash
oarbank settings set profiles '{
  "company-rust": {"extends": "rust", "env": {"CARGO_NET_GIT_FETCH_WITH_CLI": "true"},
                   "setup": "cargo install --locked cargo-nextest || true"}
}' --module ci
```

## Module settings

Set with `oarbank settings set <key> <value> --module ci`, or on the module's **Settings** tab.

| Setting | Default | Meaning |
|---|---|---|
| `github_app_id` | (required) | Your GitHub App's numeric id. |
| `repos` | `[]` | Only these repositories (`owner/name`). Empty: every repository the App is installed on that has `.oarbank/ci.toml`. |
| `poll_s` | `30` | Seconds between polls. Unchanged answers cost nothing against GitHub's rate limit. |
| `public_trust` | `collaborators` | Public pull requests: `collaborators` runs same-repository PRs by owners, members and collaborators, and waits for `/ci approve` on the rest; `approval` waits on every one. See [security.md](security.md). |
| `public_lanes` | `["linux", "vm"]` | Lanes public repositories may use. |
| `node_name` | `""` | The name a private repository's checks show for a node ("Passed in 2m 27s on build-1"). Set it per node: `oarbank settings set node_name build-1 --node build-1 --module ci`. Empty: the machine's host name. Public repositories' checks never name the node. |
| `console_url` | `""` | Where a check's **Details** link points. |
| `images` | `{}` | Image name → digest-pinned reference for the `linux` lane. |
| `profiles` | `{}` | Your profiles (above). |
| `lanes` | `{}` | Default reservation per lane, e.g. `{"linux": {"cpu": 4, "mem_gb": 6}, "macos": {"cpu": 6, "mem_gb": 10}}`. |
| `quiet_cpu` | `12` | Cores a `quiet` job reserves. Set it to your nodes' core count. |
| `vm_image` | `oarbank-ci-macos` | The Lume image the `vm` lane clones. |
| `vm_user` | `admin` | The account in that image jobs run as. |
| `github_api`, `github_git` | github.com | For GitHub Enterprise Server: `https://ghe.example.com/api/v3` and `https://ghe.example.com`. |
| `git_sources` | `[]` | Repositories on any git server, built without GitHub: `[{"name", "url", "branches", "poll_s"}]`. See [git-sources.md](git-sources.md). |
| `git_resolve_on` | `linux` | Where git sources' new commits are looked up: `linux` (a container) or `macos` (a host session). |
| `git_known_hosts` | `""` | `known_hosts` lines for git servers reached over SSH. Empty: a server's key is accepted on first use (not checked). |
| `cache_max_gb` | `40` | Per node: the most disk the CI build caches may use. Least recently used caches are deleted to fit. See [Cleanup](design.md#cleanup). |
| `mirror_keep_days` | `30` | Per node: a git mirror no job fetched for this long is deleted. |
| `min_free_gb` | `30` | Per node: below this much free disk, least recently used caches are deleted even under the budget. |

Module secrets (`oarbank secret set ci <name>`): `github_app_key` (the App's private key), `git_credentials` (git
sources: `none`, an SSH private key, or `https://USER:TOKEN@host` lines) and `vm_ssh_key` (the key that logs in to the
golden VM image).

### Images

The module accepts container images under `ghcr.io/roeehrl/oarbank-ci/` signed by `keys/images.pub`. The images are
built from [`images/`](../images) by this repository's `images` workflow every week and on changes. To run your own
images, fork the repository, generate a cosign key pair (`cosign generate-key-pair`), replace `keys/images.pub`, point
`[[sandbox.container_sets]]` in `oarbank-module.toml` at your registry, and build your own bundle. The `images`
workflow signs with the `COSIGN_PRIVATE_KEY` and `COSIGN_PASSWORD` repository secrets.
