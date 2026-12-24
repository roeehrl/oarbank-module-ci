# CI without GitHub: git sources

oarbank-ci can build repositories on any git server: GitLab, Gitea, Forgejo, Bitbucket, a bare repository over SSH,
or GitHub itself without the GitHub App. You list the repositories in the module setting `git_sources`. Oarbank finds
new commits and runs the jobs in each repository's `.oarbank/ci.toml`, and the results stay in the Oarbank console.

| | GitHub App | Git source |
|---|---|---|
| Where the repository lives | GitHub (or GitHub Enterprise Server) | Any git server reachable from your nodes |
| How new commits are found | The watcher polls GitHub's API every 30 s | A small resolve job lists the branches every `poll_s` (default 5 min) |
| Pull requests | Yes, with `/ci approve` for outside contributors | No: branches only |
| Where results appear | GitHub checks on the commit, plus the console | The console: pass or fail per job, time, node and the log's last 200 lines |
| Run on demand | `/ci rerun`, or **Run again** in the console | **Run now** in the console or `oarbank op`, on any branch, for some or all jobs |
| Schedules (`schedule = "…"`) | Yes | Yes |
| Credentials | The App's key (secret `github_app_key`) | The secret `git_credentials`: none, an SSH key, or tokens |

Both can run side by side. A repository should use only one of them, or every commit is built twice.

## Set it up

You need the module installed, approved, enabled and started, as in [setup.md](setup.md) steps 1, 4 and 6. Skip the
GitHub App steps (2, 3 and 5).

**1. Set the credentials.** Every git stage waits until the secret `git_credentials` has a value. Pick one:

```bash
# public repositories only
printf none | oarbank secret set ci git_credentials

# SSH: a deploy key (read-only) that the servers accept
oarbank secret set ci git_credentials < ~/.ssh/ci_deploy_key

# HTTPS: one line per server, in git's credential-store format
printf 'https://ci-bot:%s@git.example.com\n' "$TOKEN" | oarbank secret set ci git_credentials
```

The secret holds one value for every source. To mix servers over HTTPS, put one line per server in it. For SSH, use
one key that every server accepts.

**2. Add the sources.** This is a list of objects. Set it on the module's **Settings** tab, or:

```bash
oarbank settings set git_sources '[
  {"name": "mylib", "url": "https://git.example.com/me/mylib.git"},
  {"name": "app",   "url": "git@git.example.com:me/app.git", "branches": ["main", "release/*"], "poll_s": 120}
]' --module ci
```

| Key | Default | Meaning |
|---|---|---|
| `name` | (required) | How the console names it. Lowercase letters, digits, `.`, `_`, `-`. Unique. |
| `url` | (required) | `https://…`, `ssh://…`, `user@host:path`, `git://…` or `file:///…` (see below). |
| `branches` | what the file says | Branch names or globs to build. Empty: the `branches` of `.oarbank/ci.toml` on the default branch, plus the default branch itself. |
| `poll_s` | `300` | Seconds between looks for new commits, at least 60. `0`: never look, so only **Run now** and schedules start builds. |

**3. Pick where commits are looked up.** The resolve job needs network access to your git server, so it runs where
build jobs do:
- `linux` (the default) runs it in a container from the `base` image. That needs a container runtime on some node
  and the `images` setting ([setup.md step 4](setup.md)).
- `macos` runs it in a host session on a Mac. Use this for a fleet of Macs without a container runtime
  ([Mac nodes](setup.md#mac-nodes-the-macos-and-vm-lanes)):
  ```bash
  oarbank settings set git_resolve_on macos --module ci
  ```

**4. Check.** Within one `poll_s`, the module page's **Git sources** table shows each source with its default branch
and "last look". The **Commits** table gains a row for the newest commit of each branch it builds. A source that
can't be read shows the reason under "last error", for example an authentication failure or a branch that doesn't
exist.

## Run now

The **Run now** button on a source's row builds its default branch. With the CLI you can pick the branch and the jobs:

```bash
oarbank op mod.ci.run --json '{"source": "app", "ref": "release/2.1", "jobs": ["test", "lint"]}'
```

A run-now build runs the jobs whose `on` includes `manual`, which is the default for every job without a schedule.
Pressing it again while the first request is still being looked up does nothing. Once that run is planned, the next
press starts a new one.

To build on every push with no polling delay, set `poll_s` to 0 and call that command from your git server's
post-receive hook or its CI webhook runner.

## The jobs

Jobs run exactly as for GitHub: same lanes, profiles, images, quiet jobs, schedules and `.oarbank/ci.toml`. The
differences:

- **No pull requests.** Only branches are built, and the file's `pull_requests` key is ignored.
- **`OARBANK_CI_REPO` is the source's name**, and `OARBANK_CI_EVENT` is `push`, `manual` or `schedule`.
- **Superseding works the same way.** A newer commit on a branch cancels the jobs of the commit it replaced on that
  branch, if they have not finished.
- **Results.** Each job's result in the console has its conclusion, time, node and the log's last 200 lines
  (`log_tail`, at most 16 KB). For a job that did not pass, the last 16 KB is also kept on the commit (less when
  many of its jobs fail; the `logs` field of its `heads` record, ending with its exit code), so the console shows
  why. An exit code of 128+N means signal N stopped it (137: SIGKILL, 143: SIGTERM). Nothing is posted anywhere else.
- **A broken `.oarbank/ci.toml`** shows as a commit whose state is `done` with a "config error" summary that lists
  the problems.

Oarbank runs git jobs on their own stages: `git_linux`, `git_macos`, `git_macos_guest`, `git_vm` and the quiet `git_linux_quiet` and
`git_macos_quiet`, plus `git_resolve` and `git_resolve_mac` for the lookups. They need the same nodes as the GitHub
stages (a container runtime, or a host session on a Mac). The only difference is the secret they wait for.

## Local paths and other servers

- **`file:///path/to/repo.git`** works only when the resolve and build jobs run on the machine that has the path,
  which means host-session lanes (`git_resolve_on = "macos"`, jobs on `macos`). A container never sees the host's
  files.
- **SSH host keys.** Without the setting `git_known_hosts`, each job accepts the server's key the first time it
  connects, which means the key is not checked. To check it, paste the server's `known_hosts` lines
  (`ssh-keyscan git.example.com`, verified out of band) into `git_known_hosts`.
- **Self-signed HTTPS.** The `base` image trusts the usual public CAs only. Build your own image with your CA, or
  use SSH.

## Cost

Each look for new commits is one small Oarbank job (1 core, 0.5 GB, a few seconds) in its own campaign. That is
288 jobs a day per source at the default 5 minutes. Raise `poll_s`, or set it to 0 and trigger builds from a hook,
if that is more than you want in the console's history.

## Security

A git source is something you added yourself, so it is trusted like a private GitHub repository: everyone who can
push to a branch it builds can run code on your nodes, including the `macos` lane's host session. Add only
repositories whose committers you trust, or limit `branches` to the ones only trusted people can push to. The
credentials reach git through a private temporary file. They never appear in argv, in the checkout or in logs (the
runner redacts them). See [security.md](security.md).
