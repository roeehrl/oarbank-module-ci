# Security

CI runs code from your repositories on your machines. This page says who can make that happen, what the code can
reach, and where the credentials are.

## Who can run code on your machines

One function decides it ([`oarbank_ci/policy.py`](../oarbank_ci/policy.py)), and the watcher and the coordinator both
call it, so what GitHub shows and what Oarbank runs always agree.

| Repository | What runs |
|---|---|
| Private | Every open pull request and every push to the configured `branches`. Anyone who can push to the repository can already run code in it. |
| Public, push to a configured branch | Runs. Someone with write access merged it. |
| Public, pull request from a branch of the same repository by an owner, member or collaborator | Runs (with `public_trust = "collaborators"`, the default). |
| Public, pull request from a fork, or by anyone else | **Waits.** The commit gets a neutral `approval` check. A user with write access reviews the change and comments `/ci approve`; that approves **that exact commit**. A new push needs a new approval. |
| Public, with `public_trust = "approval"` | Every pull request waits for `/ci approve`. |

`/ci approve` and `/ci rerun` count only from users whose permission on the repository is write, maintain or admin;
the watcher asks GitHub for each commenter's permission.

Public repositories also use only the lanes in `public_lanes` (default `linux` and `vm`): a fresh container or a
throwaway VM, never a `macos` host session, whose account is shared between jobs on that node.

A host session is Oarbank's highest-trust grant: the job runs as a real local account outside the sandbox. You
approve it per module version, assign it per node, and can turn it off fleet-wide (`host_sessions` setting). Each
attempt gets a fresh home, and every process of the account is ended afterwards. The account's files outside its home,
and anything the OS lets any local user read, are visible to the job, so give host sessions only to Macs and
repositories you trust.

**Git sources** (the setting `git_sources`, no GitHub) are repositories you added yourself, so they are trusted like
private repositories: everyone who can push to a branch they build can run code on your nodes, including in a `macos`
host session. There are no pull requests and no approval step. Add only repositories whose committers you trust, or
limit each source's `branches` to the ones only trusted people can push to.

If you would rather not run outside contributions on your machines at all, keep `public_trust = "approval"` and run
fork pull requests on GitHub's hosted runners (free for public repositories) with a small workflow, and let your
fleet run the trusted pushes.

## What a job can reach

- **No credentials.** A job gets no GitHub token, not the App's key, no Oarbank secret. The checkout is done before
  the job starts, with a read-only token that is not left in the checkout (`http.extraheader` for that command
  only). Logs are scrubbed of every token value before they go to GitHub.
- **A fresh workspace.** Every job starts from a fresh checkout. Containers are created per job and removed after it.
  `macos` jobs get a fresh home and workspace, deleted after the job, and every process of the CI account is ended.
  `vm` jobs get a VM cloned for them and deleted after them.
- **The network.** The runner and the watcher, which hold the App's key, reach only `api.github.com` and
  `github.com`, through the Oarbank agent's allowlist proxy. Build containers get open network (they fetch
  dependencies): a separate full-trust grant you approve when you enable the module, and can switch off per node or
  for the whole fleet at any time (`oarbank open-network …`), which stops running containers.
- **Machine names.** Checks on private repositories say which node ran the job. Checks on public repositories don't,
  because anyone can read them. A job's own output is shown as it is, so it can still print the host name.
- **Caches** persist per node and per cache name (cargo registry, npm, gradle, uv). A job can write to them, so a
  malicious job could poison a cache other jobs then read. Caches hold downloaded packages, which the package
  managers verify against your lockfiles; still, this is why untrusted pull requests wait for approval, and why public
  repositories keep to containers and VMs.

## Credentials and where they live

| Credential | Where | Who uses it |
|---|---|---|
| The GitHub App's private key | An Oarbank module secret: encrypted on the coordinator, delivered only to the watcher and the runner stages, never shown again | The watcher (polling, creating checks) and the runner (minting tokens) |
| Installation tokens | Minted per job, valid one hour, limited to the job's repository and to `checks: write` (reporting) or `contents: read` (checkout) | The runner process, not the job |
| `vm_ssh_key` | An Oarbank module secret, for the `vm` lane | The runner, to reach the throwaway VM |
| `git_credentials` | An Oarbank module secret, delivered only to the git stages (`git_*`) | The checkout and resolve steps, through a private temporary file. It reaches them base64-encoded in the environment, never in argv. Each step unsets the variable before running git, and the runner redacts the value (and each token in it) from logs. The job's own commands never get it. |

The App itself has only checks write and read access to contents, pull requests, issues and metadata. It cannot push,
merge, change settings or read other repositories' secrets. Revoke it at any time from its GitHub page; rotate its key
there and `oarbank secret set ci github_app_key` the new one.

## Release signing and deployment secrets

Per-commit CI does not sign or deploy, and the module gives jobs no secrets. Build pull requests unsigned
(`CODE_SIGNING_ALLOWED=NO`) or ad-hoc signed. Keep signing identities, store API keys and deployment credentials in
a release process that a person starts on purpose, not in something every push triggers.

## Supply chain

- The module's bundle is verified by digest when you install it, and with Oarbank release signing on, no module code
  reaches a node until you sign the release.
- Container images are accepted only if they are under the module's registry prefix **and** signed by the key in
  `keys/images.pub`; jobs name them by digest.
- The workflows in this repository pin every third-party action by commit.

## Reporting a vulnerability

Please report security problems privately through GitHub's **Report a vulnerability** on this repository rather than
in a public issue.
