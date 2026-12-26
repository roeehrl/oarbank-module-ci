# Design

How `oarbank-ci` works inside, and why it is built this way. For using it, start with the [README](../README.md).

## Goals

- **CI on machines you own**, with results where developers already look: GitHub checks on the commit and the pull
  request.
- **Nothing to pay GitHub** and nothing GitHub can start charging for: no Actions minutes, no self-hosted runner
  registration.
- **No inbound network.** Many home and office fleets sit behind NAT with no fixed IP.
- **Isolation per job** that matches the work: containers for Linux, a clean account for Xcode, a throwaway VM for GUI
  tests.
- **Scheduling that respects the machines' other work.** Oarbank already knows which machines are busy, which have
  people at them, and what each can run.
- **Safe defaults for public repositories.**

## Why Oarbank is the engine, not GitHub's runner

The obvious alternative is to have Oarbank keep GitHub's self-hosted runner registered on each machine. We chose to
make Oarbank the CI engine instead:

| | Self-hosted GitHub runners | Oarbank as the engine (this module) |
|---|---|---|
| Cost | Subject to whatever GitHub charges for self-hosted minutes on private repositories | GitHub only receives check results |
| Placement | GitHub hands a job to any runner with the right labels; it cannot see that a machine is busy or has someone at it | Oarbank places each job by lane, cores, memory and the machine's protection rules, and moves it when a node goes away |
| Inbound | Runner long-polls GitHub (fine) but needs an App with repository administration to mint registration tokens | Read-only polling with conditional requests |
| Config | Workflow YAML and Marketplace actions | A short TOML file and profiles; no Marketplace actions |
| Lock-in | GitHub Actions' runner and its forced updates | The GitHub REST API for checks, or no GitHub at all (git sources: any git server) |

The cost is building the GitHub glue (polling, check runs, comment commands) and giving up Marketplace actions.

## Architecture

```
 GitHub  ◀── check runs (create, progress, conclude) ───────────────┐
   ▲                                                                 │
   │ poll: open PRs, branch heads, .oarbank/ci.toml, comments        │
   │ (conditional requests; 304s are free)                           │
 ┌─┴───────────────────────┐   reports    ┌──────────────────────────┴───────────┐
 │ watcher workload        │ ───────────▶ │ coordinator side (pure, no network)  │
 │ one per fleet, holds    │  (4 KiB      │ workload.report → store "heads"      │
 │ the App key             │   each)      │ campaign.tick  → campaigns, jobs,    │
 └─────────────────────────┘              │                  cancellations       │
                                          └───────────────┬──────────────────────┘
                                                          │ jobs (stage = lane)
                                          ┌───────────────▼──────────────────────┐
                                          │ runner on a node                     │
                                          │ mints tokens, checks out, reports    │
                                          │  └▶ executor: container | host       │
                                          │               session | VM           │
                                          └──────────────────────────────────────┘
```

### The watcher (workload, node side)

One instance for the whole fleet (`seat = "fleet"`); Oarbank moves it if its node goes. Every `poll_s` seconds it:

1. Lists the App's installations and their repositories (or the `repos` setting).
2. For each repository, reads the open pull requests and the heads of the configured branches. GitHub answers
   unchanged lists with `304 Not Modified`, which costs nothing against the rate limit.
3. For a new head: reads `.oarbank/ci.toml` at that commit, applies the trust policy, creates the queued check runs
   (or one `approval` or `config` check), and **reports** the head to the coordinator: repository, commit, event,
   jobs (name, lane, timeout, cores, memory) and the check run ids. Reports are batched under Oarbank's 4 KiB limit.
4. Closes the checks of superseded heads, concludes checks no node finished in time (`Lost`), reports cron
   schedules, and reads new `/ci rerun` and `/ci approve` comments.

It keeps no queue of its own. After a restart it compares the heads with the check runs the App already posted on
each commit, so nothing runs twice and nothing is missed.

### The coordinator side (pure)

Oarbank's coordinator calls the module's verbs; they have no network access and their answers are pure functions of
their input, which Oarbank's conformance kit checks.

- `workload.report` stores each reported head in the module's store (`heads`), state `new`, or `waiting` for an
  approval.
- `campaign.tick` (every few seconds) plans new heads: one campaign per commit, one job per CI job, the job's stage
  is its lane, priority pull requests > pushes > schedules. A newer head for the same branch or pull request cancels
  the older head's campaign. Due cron schedules become heads. Finished campaigns are summarized.
- Console operations (`start`, `stop`, `resume`, `rerun`, `approve`, `cancel`) turn into the same store writes and
  cancellations.

### The runner (stage, node side)

For each job, on whichever node Oarbank placed it:

1. Mints two installation tokens, both limited to the repository: `checks: write` for reporting, `contents: read` for
   the checkout. The job never sees either.
2. Marks the check `in_progress`, checks the commit out through a per-node mirror (fast fetches, submodules
   included), and reads the job from `.oarbank/ci.toml` at that commit.
3. Hands the checkout and the job's script (profile setup, then `run`) to the lane's executor. Every 30 s it posts the
   log's tail to the check.
4. Concludes the check: `success`, `failure` with the tail and annotations parsed from compiler output, `timed_out` or
   `cancelled`. Logs are scrubbed of tokens first.
5. If the node itself fails (no container runtime, the VM did not boot), it exits with Oarbank's "transient" code: the
   check goes back to `queued` and Oarbank runs the job elsewhere. Oarbank doesn't limit such retries, so the node
   does: after three failed checkouts, or 30 minutes and at least five tries of any other problem, the check fails and
   says why. A node that is only busy, or whose owner turned open networking off, doesn't count.

### Git sources (no GitHub)

The same pipeline, with a different way in and nowhere to report back to. The watcher can't do this part: a workload
reaches only the module's network allowlist (GitHub) and gets no container broker, so it can't reach an arbitrary git
server. The coordinator therefore finds new commits with jobs:

1. The control campaign's tick sees a source that is due (`poll_s`) or has a **Run now** request. It creates one
   resolve campaign with one small job on `git_resolve` (a container from the `base` image) or `git_resolve_mac` (a
   host session). The job's spec carries the branches already known and the branch patterns learned from the default
   branch's file. At most one resolve is open per source.
2. The resolve job runs `git ls-remote --symref` and picks the branches that match and changed. It fetches each one
   shallowly into a per-node mirror and reads `.oarbank/ci.toml` at that commit (at most ten branches per look). It
   returns the heads to build, the known branches, and the default branch's patterns and schedules. A server it
   can't read is a result with `error`, not an Oarbank failure, so the console can show why.
3. The resolve campaign's tick (with `campaign.tick.results`, it sees the payload) writes those heads (state `new`),
   the source's record and its schedules. Schedules the file no longer has are deleted. From there the control tick
   plans the heads like GitHub heads, on the `git_*` stages.
4. The runner does what it does for GitHub, without a reporter: it checks out through the same mirror code with the
   source's URL and `git_credentials`, runs the job, and keeps the log's tail in the result.

The git jobs need their own stages for one reason: a job waits until every secret its stage lists has a value. The
GitHub stages list `github_app_key`, so a fleet without a GitHub App would wait forever. The `git_*` stages list
`git_credentials` instead.

### Executors

| Lane | Executor | Isolation |
|---|---|---|
| `linux` | Oarbank's container broker: a fresh container per job from a digest-pinned, signed image; the checkout, a log directory and named caches mounted | Container; no secrets |
| `macos` | An Oarbank **host session**: the job runs as a dedicated, non-admin account from a pool the owner provisions, in that account's launchd user domain, with a fresh home and workspace; every process of the account is ended afterwards | Separate account; per-job simulator, deleted after |
| `macos` with `guest_run` | The build in a host session as above, then the tests through the same broker call with `guest = "xcode"`: a fresh macOS VM with a desktop, made from an image the owner built on that Mac (core 2.14) | Whole VM for the tests, deleted with the attempt |
| `vm` | From a host session: clone a golden Lume image, boot it, run over SSH, delete the clone ([vm-lane.md](vm-lane.md)) | Whole VM per job |

Xcode, `simctl` and the Virtualization framework cannot run inside Oarbank's module sandbox (it denies the XPC and
Mach services they need). Host sessions are the generic Oarbank core feature that runs a stage's command outside the
sandbox, as a pooled account, with the owner's approval per module and per node. They are useful well beyond CI (GUI
tests, VM tooling), which is why they belong in the core rather than in a helper installed beside it.

## Scheduling

- **Lanes are stages** with their own resource requirements, so a node takes only what it has cores and memory for,
  and Oarbank's protection (lower priority, pause or stop while someone uses the machine) applies to CI like to any
  other fleet work.
- **One campaign per commit.** Cancelling a superseded commit is one `campaigns.cancel`.
- **Quiet jobs** (`quiet = true`) are for tests with real-time deadlines. They run in Oarbank's run-to-completion
  stages (`linux_quiet`, `macos_quiet`): admitted only where host protection limits nothing, never slowed while they
  run, and released and requeued (uncharged) if protection has to act, rather than report a deadline miss that was not
  the code's fault. One runs at a time per node (`exclusive = "timing"`), and each reserves `quiet_cpu` cores.
- **Guest jobs** (`guest_run`) run on stages of their own (`macos_guest`, `git_macos_guest`), the only ones that reserve
  a `macos_guest`: a Mac has two, and no other job should wait for one. They are run-to-completion, since a virtual
  machine cannot be paused.
- **Schedules** fire once per matching minute (UTC), on the newest commit of the repository's first configured
  branch; missed slots are not caught up.

## Trust

See [security.md](security.md). In short: private repositories run everything; public repositories run pushes and
pull requests from trusted authors in the same repository; everything else waits for `/ci approve` on that exact
commit, and public repositories use containers and VMs only.

## Failure handling

| Failure | What happens |
|---|---|
| A node sleeps or dies mid-job | Oarbank's lease expires and it runs the job on another node; the check goes back to `queued`. |
| The coordinator is down | Nothing is scheduled; the watcher keeps polling. When it returns, heads are reported again and deduplicated. |
| The watcher's node goes | Oarbank starts the watcher on another node; it rebuilds its view from GitHub. |
| GitHub errors or rate limits | Exponential backoff up to 10 minutes, honouring `Retry-After`. |
| A check left `in_progress` with no live job | Concluded `cancelled` ("Lost") 30 minutes after the job's timeout, counted from its start; `/ci rerun` runs it again. |
| A check still `queued` | It waits its turn. After a day it is concluded `cancelled` ("Lost"). |
| Disk filling | Every job cleans up after itself, and caches and mirrors have a budget (see [Cleanup](#cleanup)). The node's doctor reports unhealthy below 30 GB free, so it takes no CI until cleaned. |
| Simulator or VM leftovers | Per-job names (`oarci-<id>`). Each job deletes its own at the end and sweeps stopped leftovers at the start. |
| A macOS guest doesn't start, or its image is gone | The job is requeued and runs again, here or on another node. |
| The App is installed on no repository | The watcher's health says "the App sees no repositories". |
| Wrong Xcode on a node | The job fails at once with the version the node has and the one the job asked for. |
| A job hangs | Its timeout stops it and concludes the check `timed_out`. Oarbank ends an attempt that is idle and prints nothing for a minute, and runs it again, so the runner prints a dot every 15 s while a job runs. |
| A newer commit | The old commit's queued jobs are cancelled and its checks concluded `cancelled` ("superseded by …"). |

## Cleanup

The module enforces cleanup itself; a repository's job script doesn't need to. Nothing a job leaves behind may make a
later job fail.

**After every job**, on every way out of it (pass, fail, timeout, configuration error, node problem):

- The runner runs each executor's cleanup, then deletes the work directory's checkout (`src/`), temp files and any
  generated script. Only `logs/` and the result stay, for Oarbank.
- On the `macos` and `vm` lanes, a job's `TMPDIR` is `tmp/` in its work directory, so it always exists and goes
  with the job. A last step runs as the job's account before the session ends. It removes the
  account's files in `/private/tmp`, `/private/var/tmp`, its `TMPDIR` (including what Xcode's tools leave in
  `TemporaryItems`) and its user cache directory, shuts down and
  deletes its `oarci-*` simulators, and removes DerivedData and `~/Library/Caches`. Oarbank's host-session helper
  then kills the account's processes and wipes its home.
- The `linux` lane runs each step in a fresh container. The `vm` lane deletes its VM clone in the job's exit trap.

**What outlives a job on purpose** is each node's CI data: build caches (`cache/<name>`) and git mirrors
(`mirrors/*.git`). Before a job, at most once an hour per node, the runner sweeps them (`oarbank_ci/janitor.py`):

- It deletes mirrors that no job has fetched for `mirror_keep_days`.
- It deletes whole cache entries, least recently used first, while the caches are over `cache_max_gb` or the disk
  has less than `min_free_gb` free.
- It deletes lock and temp files more than a day old.

The sweep never runs while another CI job on the node is using the data. Each job holds a shared lock on
`<data>/.inuse`, and the sweep needs that lock exclusively, so it skips when the lock is busy. A sweep stops after
two minutes and continues next time. The node's doctor shows the last sweep under `cleanup` and reports anything it
could not remove.

## Limits and known gaps

- GitHub's own **Re-run** button sends a webhook, which this module does not receive. Use `/ci rerun` or the console.
- **Marketplace actions** are not supported. Jobs are shell commands.
- **Linux images** are `linux/arm64` only for now.
- Per-job **secrets** (deploy keys, signing identities) are deliberately not offered to per-commit jobs. A release
  flow that a person starts is a separate design.
- **Git sources** have no pull requests, and each look for new commits is a small job in its own campaign, which shows
  up in the console's history.
- A host session is never logged in, so work that needs a desktop uses `guest_run`. Files a guest makes (result bundles,
  screenshots) are not kept, only its output.

## Code map

| Path | What |
|---|---|
| `oarbank_ci/watcher.py` | The watcher workload |
| `oarbank_ci/planner.py`, `bin/coordinator.py` | The coordinator verbs |
| `oarbank_ci/runner.py`, `node/runner.py` | The runner |
| `oarbank_ci/executors.py` | Checkout, containers, host sessions, simulators, VMs, per-job cleanup |
| `oarbank_ci/janitor.py` | The per-node sweep of caches and mirrors |
| `oarbank_ci/github.py`, `oarbank_ci/rsa.py` | GitHub REST client with ETags; App JWTs signed in pure Python |
| `oarbank_ci/config.py`, `oarbank_ci/profiles.py`, `oarbank_ci/cron.py`, `oarbank_ci/policy.py` | The repo file, profiles, cron, trust |
| `oarbank_ci/logs.py` | Log tails, redaction, annotations |
| `oarbank_ci/setup.py` | `oarbank-ci-setup`, the GitHub App manifest flow |
| `oarbank_ci/gitsource.py` | Git sources: the setting, credentials, the ls-remote and fetch scripts and their parsers |
| `tests/` | Units, the whole flow against a fake GitHub, the runner end to end with a local git origin, and git sources (resolve against a real local git server, a job, the coordinator flow) |
