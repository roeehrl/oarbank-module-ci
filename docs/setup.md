# Setup

From nothing to a green check on GitHub. Plan on about ten minutes once Oarbank is running.

Not on GitHub, or don't want a GitHub App? Do steps 1, 4 and 6 here, then follow
[git-sources.md](git-sources.md) instead of steps 2, 3, 5 and 7.

## What you need

- **An Oarbank fleet**: a coordinator and at least one node, core 2.14 or later.
  [Install Oarbank](https://docs.codonic.dev/oarbank/get-started) if you have not.
- **For the `linux` lane**: a container runtime on the nodes that should run Linux jobs (Docker, Colima on macOS, or
  Podman), switched on for Oarbank (`oarbank settings set containers on_demand --node <node>`). Apple Silicon Macs
  and arm64 Linux machines can run the published images.
- **For the `macos` lane**: Xcode on the node (`xcode-select -p` points at it, `sudo xcodebuild -runFirstLaunch` done)
  and a host-session pool ([below](#mac-nodes-the-macos-and-vm-lanes)).
- **For the `vm` lane**: [docs/vm-lane.md](vm-lane.md).
- **A GitHub account or organization** that owns the repositories. The free plan is fine.
- **[uv](https://docs.astral.sh/uv/)** on the machine where you run the setup tool.

## 1. Install the module

Download `ci-<version>.mfb` from the [releases](https://github.com/roeehrl/oarbank-module-ci/releases) and, where
the `oarbank` CLI reaches your coordinator:

```bash
oarbank module install ci-0.4.1.mfb       # verifies the bundle; enables nothing
oarbank module approve ci@0.4.1           # previews and approves its grants (below)
oarbank module enable ci@0.4.1
```

The grants you approve:

| Grant | What it allows |
|---|---|
| Network allowlist: `api.github.com`, `github.com` | The watcher and the runner talk to GitHub, and nothing else, through the agent's proxy. |
| **Open network for containers** (full trust) | Build containers reach any address: jobs download toolchains and dependencies. You can switch it off per node or for the fleet at any time (`oarbank open-network …`); `linux` jobs then wait for another node. |
| Container image set `ci` | Images under `ghcr.io/roeehrl/oarbank-ci/` signed by the module's key. |

If release signing is on (the default), sign the releases `oarbank release list` shows as waiting
(`oarbank release sign <release> --promote`). The module's console page then shows **Getting this module running**,
the checklist the rest of this page fills in.

You can also build the bundle yourself from a checkout: `uv run oarbank-sdk bundle build . -o ci.mfb`.

## 2. Create the GitHub App

The module talks to GitHub as a GitHub App: only Apps can create check runs, their tokens last an hour, and they can
be limited to one repository at a time.

```bash
uvx --from git+https://github.com/roeehrl/oarbank-module-ci oarbank-ci-setup
# for an organization:   ... oarbank-ci-setup --org my-org
# GitHub Enterprise:     ... oarbank-ci-setup --github https://ghe.example.com
```

It opens a local page with one button. GitHub asks you to confirm the App's name (it must be unique on GitHub; pass
`--name` to choose one), then sends you back. The tool saves the private key to
`~/.config/oarbank-ci/<app>.private-key.pem` (readable only by you) and prints what to run next. The App asks for:

| Permission | Why |
|---|---|
| Checks: write | Report each job as a check run |
| Contents: read | Read `.oarbank/ci.toml` and check out the commit |
| Pull requests: read | Find open pull requests and their heads |
| Issues: read | Read `/ci rerun` and `/ci approve` comments |
| Metadata: read | Required by GitHub for every App |

It subscribes to no webhooks.

Prefer doing it by hand? Create an App under **Settings → Developer settings → GitHub Apps** with the permissions
above, webhooks off, then generate a private key.

## 3. Hand the App to the module

The setup tool prints these with your values filled in:

```bash
oarbank settings set github_app_id 1234567 --module ci
oarbank secret set ci github_app_key < ~/.config/oarbank-ci/oarbank-ci.private-key.pem
```

`oarbank secret set` stores the key encrypted on the coordinator and prints its fingerprint; the console never shows
it again. Once it is set you can delete the file, or keep it somewhere safe (GitHub cannot show it again, but you can
always generate a new key on the App's page).

## 4. Point the linux lane at the images

Jobs on the `linux` lane run in images this project builds, signs and publishes to
`ghcr.io/roeehrl/oarbank-ci/*`. Oarbank runs an image only by digest, so tell the module which digests to use. Each
release's notes give the command with the current digests:

```bash
oarbank settings set images '{"base": "ghcr.io/roeehrl/oarbank-ci/base@sha256:…", "rust": "…", "android": "…", "node": "…", "python": "…"}' --module ci
```

Only images under that prefix and signed by the key in `keys/images.pub` are accepted (the module's container set),
so updating a digest needs no new approval. To use your own images, see [config.md](config.md#images).

## 5. Install the App on your repositories

Open the install link the setup tool printed (`https://github.com/apps/<app>/installations/new`) and choose the
repositories. By default the module runs CI for every repository the App can see **that has a `.oarbank/ci.toml`**.
To narrow it further:

```bash
oarbank settings set repos my-org/app,my-org/lib --module ci
```

## 6. Start it

```bash
oarbank op mod.ci.start          # or the console: Modules → ci → Start CI
```

The watcher (an Oarbank workload, one instance for the fleet) starts polling. Its health is on the module page:
"polled at …" means it reached GitHub with the App.

## Mac nodes: the `macos` and `vm` lanes

These lanes run as an Oarbank **host session**: a pooled local account on the Mac, in its own launchd user domain,
outside the module sandbox. Each attempt gets a fresh home that is wiped afterwards, and every process of the
account is ended. Only the node caches (`data:cache`, `data:mirrors`) persist. It is Oarbank's highest-trust grant,
so it takes three steps from you:

1. **Create the pool** on each Mac that should run them (two slots means two jobs at a time):
   ```bash
   sudo oarbank-node host-session-pool create oarbank-ci --slots 2 --modules ci
   ```
2. **Approve** the module's host-session request when you approve its grants. It shows as HIGHEST TRUST, and its open
   network joins the containers' open-network grant.
3. **Assign** the pool to the module on each node:
   ```bash
   oarbank host-session assign <node> ci
   ```

**For jobs with a `guest_run`** (Mac app and UI tests), also build the macOS guest image `xcode` on the Mac, from its
own Xcode. It needs Apple silicon and macOS 27 or later:

```bash
sudo oarbank-node macos-guest build xcode
```

Such jobs wait (`MACOS_GUEST_IMAGE_MISSING`) until a node has the image. Other `macos` jobs don't need it.

Until the pool is assigned, `macos` jobs wait. `oarbank explain` names the reason (`HOST_SESSION_NOT_ASSIGNED`, `_POOL_MISSING`,
`_BUSY` …). You can turn host sessions off everywhere at once with the `host_sessions` setting.

## 7. Add a repository

Commit a `.oarbank/ci.toml` ([add-a-repo.md](add-a-repo.md)) and push:

```toml
version = 1
branches = ["main"]

[[job]]
name = "hello"
lane = "linux"
run = "echo hello from $(uname -m); git log -1 --oneline"
```

Within one poll interval (30 s by default) the commit shows a queued `hello` check, then in progress with a live log
tail, then the result. The check's **Details** link goes to `console_url` if you set it (for example your console's
CI page), else to GitHub's check page.

## Checking that it works

| Symptom | Look at |
|---|---|
| No check appears | Module page → watcher health. "not configured" → steps 2–3. A GitHub error → the App's id, key, installation. Is the repo in `repos` (if set)? Does the commit have `.oarbank/ci.toml`? |
| One failing `config` check | The file has an error; the check lists each problem with its path. |
| Check stays queued | No node can take the job: `oarbank explain` on the job, or the module's **Nodes** tab (container runtime off, platform, not enough free cores or memory). |
| "Queued again: … no container runtime" | The node that took it has no container runtime for Oarbank; Oarbank moves it to another node. |
| "Queued again: … open-network grant" or "… turned open networking off" | Approve the module's open-network grant, or resume open networking on that node. |
| `approval` check, neutral | A pull request in a public repository waiting for a maintainer: comment `/ci approve`. See [security.md](security.md). |

Re-run a job: comment `/ci rerun` on the pull request (users with write access), or use **Run again** on the module
page. GitHub's own "Re-run" button needs webhooks, which this module does not use.

## Updating

Install the new bundle and enable it (`oarbank module install`, then `enable` or a canary and `promote`). Jobs in
flight finish on the version they started with. Image digests change only when you set `images`.
