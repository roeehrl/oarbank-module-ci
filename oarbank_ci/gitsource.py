"""Git sources: repositories on any git server, built without GitHub.

A source is one entry of the module setting `git_sources`:

    {"name": "mylib", "url": "https://git.example.com/me/mylib.git", "branches": ["main", "release/*"],
     "poll_s": 300}

There is no GitHub App and no watcher for these. The coordinator finds new commits with small `resolve` jobs, one per
source every `poll_s` seconds (0: only "Run now" and schedules). A resolve job lists the remote's branches with
`git ls-remote`. For each branch whose newest commit changed, it reads `.oarbank/ci.toml` at that commit and reports the
jobs to run. The jobs then run like GitHub jobs, on the git_* stages, and their results stay in the Oarbank console.

Resolve jobs and CI jobs reach the git server from a build container or a host session (both have open network), never
from the module sandbox, which only reaches GitHub.

Credentials come from the module secret `git_credentials`, one value for every source:
- `none`: public repositories, or a local path (`file://`, host-session lanes only);
- an SSH private key (`-----BEGIN ... PRIVATE KEY-----`), for `ssh://` and `git@host:path` URLs;
- lines in git's credential-store format, `https://USER:TOKEN@host`, one per server.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import re
from dataclasses import dataclass

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
URL = re.compile(r"^(https?://\S+|ssh://\S+|git://\S+|file:///\S*|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:\S+)$")
DEFAULT_POLL_S = 300
MIN_POLL_S = 60
MAX_FETCH = 10                    # branches read per resolve job; the rest wait for the next poll
MAX_CONFIG_BYTES = 64 * 1024
MARK_LS, MARK_CFG = "::oarci-ls ", "::oarci-cfg "


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    branches: tuple[str, ...] = ()       # empty: what the default branch's ci.toml says, else the default branch
    poll_s: int = DEFAULT_POLL_S         # 0: never polled (Run now and schedules only)

    @property
    def mirror(self) -> str:
        """The node cache's bare mirror for this source (kept across jobs)."""
        return "git-" + self.name + "-" + hashlib.sha256(self.url.encode()).hexdigest()[:12]


def parse(entries) -> tuple[list[Source], list[str]]:
    """The setting `git_sources` -> (valid sources, problems). An invalid entry is left out, never guessed at."""
    sources, problems, seen = [], [], set()
    if entries is None:
        return [], []
    if not isinstance(entries, list):
        return [], ["git_sources: a list"]
    for i, e in enumerate(entries):
        p = f"git_sources[{i}]"
        if not isinstance(e, dict):
            problems.append(f"{p}: an object")
            continue
        name, url = e.get("name"), e.get("url")
        if not isinstance(name, str) or not NAME.match(name):
            problems.append(f"{p}.name: lowercase letters, digits, '.', '_' or '-'")
            continue
        if name in seen:
            problems.append(f"{p}.name: {name!r} is used twice")
            continue
        if not isinstance(url, str) or not URL.match(url):
            problems.append(f"{p}.url: an https://, ssh://, git://, file:// or user@host:path URL")
            continue
        branches = e.get("branches") or []
        if not isinstance(branches, list) or not all(isinstance(b, str) and b for b in branches):
            problems.append(f"{p}.branches: a list of branch names or patterns")
            continue
        poll = e.get("poll_s", DEFAULT_POLL_S)
        if isinstance(poll, bool) or not isinstance(poll, int) or (poll != 0 and poll < MIN_POLL_S):
            problems.append(f"{p}.poll_s: 0 (never) or at least {MIN_POLL_S}")
            continue
        seen.add(name)
        sources.append(Source(name, url, tuple(branches), poll))
    return sources, problems


def find(entries, name: str) -> Source | None:
    return next((s for s in parse(entries)[0] if s.name == name), None)


def credentials(secret: str | None) -> str:
    """The secret's value, or "" for none."""
    v = (secret or "").strip()
    return "" if v.lower() in ("", "none") else v + "\n"


def redactions(creds: str) -> list[str]:
    """Strings that must never appear in a log: the whole value and each token of a credential-store line."""
    out = [creds.strip()] if creds.strip() else []
    for line in creds.splitlines():
        m = re.match(r"^\w+://([^:@/]+):([^@]+)@", line.strip())
        if m:
            out.append(m.group(2))
    return [x for x in out if len(x) >= 6]


def git_env(src: Source, creds: str, known_hosts: str = "") -> dict:
    """What the checkout and resolve scripts need. The credentials travel base64-encoded in the environment (never in
    argv); the scripts write them to a private temporary file and unset the variable before running git."""
    env = {"OARBANK_CI_GIT_URL": src.url, "OARBANK_CI_MIRROR": src.mirror, "OARBANK_CI_REPO": src.name}
    if creds:
        env["OARBANK_CI_GIT_CREDS"] = base64.b64encode(creds.encode()).decode()
    if known_hosts.strip():
        env["OARBANK_CI_KNOWN_HOSTS"] = known_hosts.strip()
    return env


# Sourced by the checkout and resolve scripts: credentials from the environment to a private temp dir.
GIT_AUTH = r'''
_oc_tmp="$(mktemp -d)"; trap 'rm -rf "$_oc_tmp"' EXIT
export GIT_TERMINAL_PROMPT=0
# Mirrors are shared between the node's CI accounts, so git must not refuse one another account last wrote
# (safe.directory). The empty credential.helper drops helpers from the system config (Xcode's osxkeychain), which
# cannot reach a keychain in a CI session and only print errors.
export GIT_CONFIG_COUNT=2 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*' \
  GIT_CONFIG_KEY_1=credential.helper GIT_CONFIG_VALUE_1=''
if [ -n "${OARBANK_CI_GIT_CREDS:-}" ]; then
  ( umask 077; printf '%s' "$OARBANK_CI_GIT_CREDS" | base64 -d > "$_oc_tmp/c" )
  if grep -q -- '-----BEGIN' "$_oc_tmp/c"; then
    if [ -n "${OARBANK_CI_KNOWN_HOSTS:-}" ]; then printf '%s\n' "$OARBANK_CI_KNOWN_HOSTS" > "$_oc_tmp/kh"; _oc_sc=yes
    else : > "$_oc_tmp/kh"; _oc_sc=accept-new; fi
    export GIT_SSH_COMMAND="ssh -i $_oc_tmp/c -o IdentitiesOnly=yes -o BatchMode=yes -o UserKnownHostsFile=$_oc_tmp/kh -o StrictHostKeyChecking=$_oc_sc"
  else
    export GIT_CONFIG_COUNT=3 GIT_CONFIG_KEY_2=credential.helper GIT_CONFIG_VALUE_2="store --file=$_oc_tmp/c"
  fi
fi
unset OARBANK_CI_GIT_CREDS

# One job at a time per mirror on a node. A job host protection froze keeps its lock until it resumes (at most 10
# minutes, then Oarbank stops it); a stopped or killed job leaves the lock behind, found stale once its holder stops
# touching it. Holding the lock, git's own lock files in the mirror belong to nobody (a fetch killed halfway leaves
# them) and are removed, and a mirror git cannot read is made again.
oc_lock() {
  _oc_l="$1.lock.d"; _oc_said=""
  while ! mkdir "$_oc_l" 2>/dev/null; do
    _oc_m="$(stat -c %Y "$_oc_l" 2>/dev/null || stat -f %m "$_oc_l" 2>/dev/null || date +%s)"
    if [ $(( $(date +%s) - _oc_m )) -gt "${OARBANK_CI_LOCK_STALE_S:-900}" ]; then
      echo "removing a stale lock on $(basename "$1") (its job is gone)"; rm -rf "$_oc_l"; continue
    fi
    [ -n "$_oc_said" ] || { echo "waiting for another job to finish updating $(basename "$1")"; _oc_said=1; }
    sleep 2
  done
  # the holder's heartbeat: it ends with the job, even one killed without a chance to clean up
  ( while sleep 60; do kill -0 $$ 2>/dev/null && touch "$_oc_l" 2>/dev/null || exit 0; done ) \
    </dev/null >/dev/null 2>&1 &
  _oc_hb=$!
  trap 'kill "$_oc_hb" 2>/dev/null; rm -rf "$_oc_tmp" "$_oc_l"' EXIT
  if [ -d "$1" ]; then
    find "$1" -name '*.lock' -type f -delete 2>/dev/null || true
    git -C "$1" rev-parse --git-dir >/dev/null 2>&1 \
      || { echo "rebuilding the unreadable mirror $(basename "$1")"; rm -rf "$1"; }
  fi
  [ -d "$1" ] || git init -q --bare "$1"
}
oc_unlock() { kill "$_oc_hb" 2>/dev/null || true; rm -rf "$_oc_l"; trap 'rm -rf "$_oc_tmp"' EXIT; }
'''

LS_SCRIPT = "set -euo pipefail\n" + GIT_AUTH + r'''
for i in 1 2 3; do
  if out="$(git ls-remote --symref "$OARBANK_CI_GIT_URL" HEAD 'refs/heads/*')"; then break; fi
  [ "$i" = 3 ] && { echo "git ls-remote failed"; exit 3; }
  sleep $((i * 5))
done
printf '%s\n' "$out" | sed 's/^/::oarci-ls /'
'''

FETCH_SCRIPT = "set -euo pipefail\n" + GIT_AUTH + r'''
m="${OARBANK_CI_MIRRORS}/${OARBANK_CI_MIRROR}-cfg.git"   # shallow; the checkout keeps a full mirror
mkdir -p "$OARBANK_CI_MIRRORS"
oc_lock "$m"
printf '%s\n' "$OARBANK_CI_FETCH" | while IFS= read -r b; do
  [ -n "$b" ] || continue
  if ! git -C "$m" fetch -q --depth 1 --no-tags "$OARBANK_CI_GIT_URL" "+refs/heads/$b:refs/oarci/$b"; then
    echo "::oarci-cfg $b ! fetch-failed"; continue
  fi
  sha="$(git -C "$m" rev-parse "refs/oarci/$b")"
  if git -C "$m" cat-file -e "$sha:.oarbank/ci.toml" 2>/dev/null; then
    echo "::oarci-cfg $b $sha $(git -C "$m" show "$sha:.oarbank/ci.toml" | head -c 65537 | base64 | tr -d '\n')"
  else
    echo "::oarci-cfg $b $sha -"
  fi
done
oc_unlock
'''


def parse_ls(log: str) -> tuple[str, dict[str, str]]:
    """`git ls-remote --symref` lines (marked) -> (default branch or "", {branch: sha})."""
    default, heads = "", {}
    for line in log.splitlines():
        if not line.startswith(MARK_LS):
            continue
        body = line[len(MARK_LS):]
        if body.startswith("ref: ") and body.endswith("\tHEAD"):
            ref = body[5:-5]
            if ref.startswith("refs/heads/"):
                default = ref[len("refs/heads/"):]
            continue
        parts = body.split("\t")
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{40}", parts[0]) and parts[1].startswith("refs/heads/"):
            heads[parts[1][len("refs/heads/"):]] = parts[0]
    return default, heads


def parse_cfg(log: str) -> dict[str, tuple[str, str | None]]:
    """Marked fetch lines -> {branch: (sha or "!", config text or None)}."""
    out = {}
    for line in log.splitlines():
        if not line.startswith(MARK_CFG):
            continue
        parts = line[len(MARK_CFG):].split(" ")
        if len(parts) != 3:
            continue
        b, sha, data = parts
        if sha == "!":
            out[b] = ("!", None)
            continue
        if data == "-":
            out[b] = (sha, None)
            continue
        try:
            raw = base64.b64decode(data)
        except ValueError:
            out[b] = (sha, "")
            continue
        out[b] = (sha, raw[:MAX_CONFIG_BYTES + 1].decode("utf-8", errors="replace"))
    return out


def matches(branch: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(branch, p) for p in patterns)


def plan_fetch(default: str, heads: dict, patterns, known: dict, want_ref: str = "") -> tuple[list[str], dict]:
    """Which branches to read now, and every matched branch's newest commit. A manual run reads just its branch."""
    if want_ref:
        return ([want_ref] if want_ref in heads else []), {}
    pats = list(patterns) or ([default] if default else [])
    matched = {b: s for b, s in heads.items() if b == default or matches(b, pats)}
    changed = [b for b in sorted(matched, key=lambda b: (b != default, b)) if known.get(b) != matched[b]]
    return changed[:MAX_FETCH], matched
