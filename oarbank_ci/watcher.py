"""The watcher: the module's one workload (`seat = "fleet"`). It polls GitHub and tells the coordinator what to run.
Git sources (the setting git_sources) do not use it: see gitsource.py.

Every `poll_s` seconds, for each repository the GitHub App is installed on:
1. Read `.oarbank/ci.toml` on the default branch. A repository without one is not built.
2. Collect heads: the newest commit of each configured branch, and of each open pull request.
3. For each head not seen yet, read the config at that commit, decide with `policy.decide`, create the check runs
   (queued, or one `approval` check when a maintainer has to approve), and report the head to the coordinator.
4. Close check runs a newer commit superseded, and runs that a lost job left in progress.
5. Read new comments: `/ci rerun` and `/ci approve` from users with write access.

The watcher keeps no state the fleet depends on. After a restart it treats a head as seen when GitHub already has this
App's check runs on that commit, so nothing runs twice and nothing is missed.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import config, github, policy

POLL_S = 30
APPROVAL_CHECK = "approval"
CONFIG_CHECK = "config"
COMMANDS = ("/ci rerun", "/ci approve")
LOST_GRACE_S = 1800
QUEUED_MAX_S = 86400            # a check may wait this long for a free node


def now_iso(t: float | None = None) -> str:
    return dt.datetime.fromtimestamp(t or time.time(), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_time(text) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Settings:
    app_id: str = ""
    api: str = github.API
    poll_s: float = POLL_S
    public_trust: str = "collaborators"
    public_lanes: tuple = policy.DEFAULT_PUBLIC_LANES
    console_url: str = ""
    repos: tuple = ()                 # empty: every repository the App is installed on

    @classmethod
    def load(cls, doc: dict) -> "Settings":
        return cls(app_id=str(doc.get("github_app_id") or ""), api=str(doc.get("github_api") or github.API),
                   poll_s=max(10.0, float(doc.get("poll_s") or POLL_S)),
                   public_trust=str(doc.get("public_trust") or "collaborators"),
                   public_lanes=tuple(doc.get("public_lanes") or policy.DEFAULT_PUBLIC_LANES),
                   console_url=str(doc.get("console_url") or ""), repos=tuple(doc.get("repos") or ()))


@dataclass
class Tracked:
    """What the watcher remembers about one PR or branch: its newest commit and the check runs it created."""
    sha: str
    checks: dict = field(default_factory=dict)     # job -> check run id
    created: float = 0.0
    timeouts: dict = field(default_factory=dict)   # job -> timeout_s


NO_REPOS = "the App sees no repositories: install it on them on GitHub (and check the setting repos)"


class Watcher:
    def __init__(self, app: github.App, settings: Settings, report, log=print, clock=time.time):
        self.app, self.s, self.report, self.log, self.clock = app, settings, report, log, clock
        self.tracked: dict[tuple, Tracked] = {}      # (repo, where) -> Tracked
        self.seen: set[tuple] = set()               # (repo, event, where, sha)
        self.comments_since: dict[str, str] = {}    # repo -> ISO time
        self.schedules: dict[str, str] = {}         # repo -> last reported schedules digest
        self.repos_seen: int | None = None          # repositories the last pass could see (None: no pass yet)

    # ---- one pass ------------------------------------------------------------------------------------------------
    def poll_once(self):
        count = 0
        for inst in self.app.installations():
            iid = int(inst["id"])
            http = github.Http(self.app.token(iid), self.s.api, self.app.opener)
            for repo in github.installation_repos(http):
                full = repo["full_name"]
                if repo.get("archived") or repo.get("disabled"):
                    continue
                if self.s.repos and full not in self.s.repos:
                    continue
                count += 1
                try:
                    self.poll_repo(http, iid, repo)
                except github.GitHubError as e:
                    if e.transient:
                        raise
                    self.log(f"{full}: {e}")
        if count != self.repos_seen:
            self.log(f"watching {count} repositories" if count else NO_REPOS)
        self.repos_seen = count

    def poll_repo(self, http: github.Http, iid: int, repo: dict):
        full, private, default = repo["full_name"], bool(repo.get("private")), repo.get("default_branch") or "main"
        default_sha = github.branch_head(http, full, default)
        if not default_sha:
            return
        # The default branch's file says which branches and schedules run. Without one, pull requests still run
        # (each from the file at its own head), so a repository can try CI in a pull request before merging it.
        text = github.read_file(http, full, config.PATH, default_sha)
        base_cfg = None
        heads: list[tuple[str, str, str, dict]] = []        # (event, where, sha, extra)
        if text is not None:
            try:
                base_cfg = config.parse(text)
            except config.ConfigError:
                heads.append(("push", f"branch/{default}", default_sha, {"ref": default}))   # its `config` check says why
        if base_cfg:
            self.report_schedules(full, private, iid, default, default_sha, base_cfg)
            for b in self.branches(http, full, base_cfg.branches):
                sha = github.branch_head(http, full, b)
                if sha:
                    heads.append(("push", f"branch/{b}", sha, {"ref": b}))
        if base_cfg is None or base_cfg.pull_requests:
            for pr in github.open_pulls(http, full):
                heads.append(("pull_request", f"pr/{pr['number']}", pr["head"]["sha"], {
                    "ref": pr["head"]["ref"], "pr": pr["number"],
                    "head_repo": (pr["head"].get("repo") or {}).get("full_name") or "",
                    "assoc": pr.get("author_association") or "NONE"}))
        open_where = {w for _, w, _, _ in heads}
        for (r, w) in list(self.tracked):
            if r == full and w.startswith("pr/") and w not in open_where:
                self.tracked.pop((r, w))                     # closed PR
        for event, where, sha, extra in heads:
            self.handle_head(http, iid, full, private, event, where, sha, extra)
        self.poll_comments(http, iid, full, private)
        self.reconcile(http, full)

    def branches(self, http: github.Http, full: str, patterns: tuple) -> list[str]:
        exact = [p for p in patterns if not any(c in p for c in "*?[")]
        globs = [p for p in patterns if p not in exact]
        names = list(exact)
        if globs:
            for b in http.paginate(f"/repos/{full}/branches", limit=500):
                if any(fnmatch.fnmatchcase(b["name"], g) for g in globs) and b["name"] not in names:
                    names.append(b["name"])
        return names

    # ---- heads --------------------------------------------------------------------------------------------------------
    def handle_head(self, http, iid, full, private, event, where, sha, extra, nonce="", force=False):
        key = (full, event, where, sha)
        if key in self.seen and not force:
            return
        prev = self.tracked.get((full, where))
        if not force and self.already_on_github(http, full, sha):
            self.seen.add(key)
            if not prev or prev.sha != sha:
                self.tracked[(full, where)] = Tracked(sha, {}, self.clock())
            return
        if prev and prev.sha != sha:
            self.close_superseded(http, full, prev, sha)
        text = github.read_file(http, full, config.PATH, sha)
        self.seen.add(key)
        if text is None:
            return                                           # this commit has no CI config: nothing to build
        head = policy.Head(full, private, sha, event, extra.get("ref", ""), extra.get("pr"),
                           extra.get("head_repo") or full, extra.get("assoc"))
        base = {"t": "head", "repo": full, "sha": sha, "event": event, "ref": extra.get("ref", ""),
                "pr": extra.get("pr"), "private": private, "installation": iid,
                "head_repo": extra.get("head_repo") or full, "nonce": nonce}
        try:
            cfg = config.parse(text)
        except config.ConfigError as e:
            self.check(http, full, sha, CONFIG_CHECK, "completed", conclusion="failure",
                       title=".oarbank/ci.toml is not valid", summary="\n".join(f"- {p}" for p in e.problems[:50]))
            self.report({**base, "jobs": [], "config_error": "; ".join(e.problems)[:1000]})
            return
        jobs = cfg.jobs_for(event)
        if not jobs:
            return
        decision = policy.decide(head, self.s.public_trust)
        if decision.needs_approval:
            self.check(http, full, sha, APPROVAL_CHECK, "completed", conclusion="neutral",
                       title="Waiting for a maintainer", summary=decision.reason)
            self.report({**base, "jobs": [j.compact() for j in jobs], "waiting": True})
            self.tracked[(full, where)] = Tracked(sha, {}, self.clock())
            return
        if not decision.run:
            return
        checks, timeouts, runnable = {}, {}, []
        for j in jobs:
            if not policy.lane_allowed(private, j.lane, self.s.public_lanes):
                self.check(http, full, sha, j.name, "completed", conclusion="skipped",
                           title=f"The {j.lane} lane is not used for public repositories",
                           summary="Public repositories run only in fresh containers and throwaway VMs on this fleet.")
                continue
            run = self.check(http, full, sha, j.name, "queued", title="Queued",
                             summary=f"Waiting for a node ({j.lane} lane). Why this runs: {decision.reason}.")
            checks[j.name], timeouts[j.name] = int(run["id"]), j.timeout_s
            runnable.append(j)
        if not runnable:
            return
        self.tracked[(full, where)] = Tracked(sha, checks, self.clock(), timeouts)
        self.report_jobs(base, runnable, checks)

    def report_jobs(self, base: dict, jobs: list, checks: dict):
        """One report per batch of jobs that fits the 4 KiB limit."""
        batch: list = []
        for j in jobs:
            trial = batch + [j]
            doc = {**base, "jobs": [x.compact() for x in trial], "checks": {x.name: checks[x.name] for x in trial}}
            if len(json.dumps(doc, separators=(",", ":"))) > 3800 and batch:
                self.report({**base, "jobs": [x.compact() for x in batch],
                             "checks": {x.name: checks[x.name] for x in batch},
                             "nonce": (base.get("nonce") or "") + f"#{len(batch)}{batch[0].name}"[:20]})
                batch = [j]
            else:
                batch = trial
        if batch:
            self.report({**base, "jobs": [x.compact() for x in batch], "checks": {x.name: checks[x.name] for x in batch}})

    def already_on_github(self, http, full: str, sha: str) -> bool:
        if not self.s.app_id:
            return False
        try:
            return bool(github.check_runs_for(http, full, sha, self.s.app_id))
        except github.GitHubError as e:
            if e.status == 404:
                return False
            raise

    def check(self, http, full, sha, name, status, conclusion=None, title="", summary=""):
        fields = {"name": name, "head_sha": sha, "status": status, "external_id": f"{sha[:12]}:{name}",
                  "output": {"title": title[:255] or name, "summary": summary[:60000] or title}}
        if self.s.console_url:
            fields["details_url"] = self.s.console_url
        if conclusion:
            fields["conclusion"] = conclusion
        return github.create_check_run(http, full, **fields)

    def close_superseded(self, http, full: str, prev: Tracked, new_sha: str):
        for name, cid in prev.checks.items():
            try:
                run = http.get(f"/repos/{full}/check-runs/{cid}")
                if run.get("status") != "completed":
                    github.update_check_run(http, full, cid, status="completed", conclusion="cancelled",
                                            output={"title": "Superseded", "summary": f"A newer commit ({new_sha[:7]}) "
                                                    "replaced this one."})
            except github.GitHubError as e:
                if not e.transient:
                    continue
                raise

    def reconcile(self, http, full: str):
        """A check still in progress long after its job's time limit means the job was lost (its node vanished). Close
        it, so a PR never shows a check that will never finish. The limit counts from the job's start: a queued check
        only waits its turn behind other jobs, so it gets a day."""
        now = self.clock()
        for (r, _w), t in self.tracked.items():
            if r != full:
                continue
            for name, cid in list(t.checks.items()):
                if now - t.created < t.timeouts.get(name, 3600) + LOST_GRACE_S:
                    continue
                try:
                    run = http.get(f"/repos/{full}/check-runs/{cid}")
                except github.GitHubError:
                    continue
                if run.get("status") != "completed":
                    if run.get("status") == "in_progress":
                        since, limit = iso_time(run.get("started_at")) or t.created, t.timeouts.get(name, 3600) + LOST_GRACE_S
                    else:
                        since, limit = t.created, QUEUED_MAX_S
                    if now - since < limit:
                        continue
                    github.update_check_run(http, full, cid, status="completed", conclusion="cancelled",
                                            output={"title": "Lost", "summary": "No node finished this job in time. "
                                                    "Comment `/ci rerun` to run it again."})
                t.checks.pop(name, None)

    # ---- schedules and comments ------------------------------------------------------------------------------------
    def report_schedules(self, full, private, iid, ref, sha, cfg: config.Config):
        jobs = [[j.name, j.schedule, j.lane, j.timeout_s, j.mode] for j in cfg.jobs if j.schedule]
        if not policy.lane_allowed(private, "macos", self.s.public_lanes):
            jobs = [j for j in jobs if policy.lane_allowed(private, j[2], self.s.public_lanes)]
        digest = json.dumps([jobs, sha])
        if self.schedules.get(full) == digest:
            return
        self.schedules[full] = digest
        if jobs:
            self.report({"t": "schedules", "repo": full, "ref": ref, "sha": sha, "private": private,
                         "installation": iid, "jobs": jobs})

    def poll_comments(self, http, iid, full, private):
        since = self.comments_since.get(full)
        if since is None:                                    # first pass: only comments from now on
            self.comments_since[full] = now_iso(self.clock())
            return
        newest = since
        for c in github.comments_since(http, full, since):
            newest = max(newest, c.get("created_at") or newest)
            body = (c.get("body") or "").strip().lower()
            cmd = next((x for x in COMMANDS if body.startswith(x)), None)
            if not cmd or "/pull/" not in (c.get("html_url") or ""):
                continue
            user = (c.get("user") or {}).get("login", "")
            if github.permission(http, full, user) not in policy.WRITE_ROLES:
                continue
            number = int(c["issue_url"].rsplit("/", 1)[1])
            pr = http.get(f"/repos/{full}/pulls/{number}")
            if pr.get("state") != "open":
                continue
            sha = pr["head"]["sha"]
            extra = {"ref": pr["head"]["ref"], "pr": number,
                     "head_repo": (pr["head"].get("repo") or {}).get("full_name") or "",
                     "assoc": pr.get("author_association") or "NONE"}
            if cmd == "/ci approve":
                if private:
                    continue
                extra["assoc"] = "OWNER"                     # approved: run as if a trusted author opened it
                extra["head_repo"] = full
                self.handle_head(http, iid, full, private, "pull_request", f"pr/{number}", sha, extra,
                                 nonce=f"approve-{c['id']}", force=True)
            else:
                self.handle_head(http, iid, full, private, "pull_request", f"pr/{number}", sha, extra,
                                 nonce=f"rerun-{c['id']}", force=True)
        self.comments_since[full] = newest


# ---- the workload process -----------------------------------------------------------------------------------------------

def _read_json(env: str) -> dict:
    p = os.environ.get(env)
    if not p:
        return {}
    try:
        return dict(json.loads(Path(p).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def run() -> int:
    from oarbank_sdk import workload as wl

    ctl = wl.ControlWatch()
    st = _StatusFile(Path(".watcher-status.json"))
    secrets = wl.secrets()
    settings = Settings.load(_read_json("OARBANK_SETTINGS_FILE"))
    key = secrets.get("github_app_key")
    w = None
    app = None
    if key and settings.app_id:
        try:
            app = github.App(settings.app_id, key, settings.api)
        except Exception as e:                             # noqa: BLE001 (a bad key: say so and stay up)
            wl.log(f"the secret github_app_key can't be used: {type(e).__name__}: {e}")
            st.set(True, "GitHub App key unusable (see the workload log); git sources still run")
    if app is not None:
        w = Watcher(app, settings, report=wl.report, log=lambda m: wl.log(m))
        st.set(True, "starting")
    elif not (key and settings.app_id):
        # Not broken, just not set up yet: stay up and say so. The agent restarts the workload when settings change.
        # Git sources need no watcher (the coordinator's resolve jobs find their commits), so this is fine on its own.
        wl.log("GitHub is not set up (secret github_app_key, setting github_app_id); git sources run without it")
        st.set(True, "GitHub not configured (git sources, if any, run without the watcher)")
    backoff, next_poll, was_paused = settings.poll_s, 0.0, False
    while not ctl.stop:
        if ctl.pause != was_paused:
            was_paused = ctl.pause
            wl.progress("paused" if ctl.pause else "resumed")
            st.paused = ctl.pause
            st.write()
        if w is not None and not ctl.pause and time.time() >= next_poll:
            try:
                w.poll_once()
                backoff = settings.poll_s
                st.set(True, f"polled at {now_iso()}: " + (f"{w.repos_seen} repositories" if w.repos_seen else NO_REPOS))
                wl.progress("poll")
            except github.GitHubError as e:
                backoff = min(600.0, max(backoff * 2, e.retry_after or 0))
                wl.error(f"GitHub: {e}; next try in {backoff:.0f} s")
                st.set(e.transient, str(e))
            except Exception as e:                              # noqa: BLE001 (keep watching; the log says why)
                backoff = min(600.0, backoff * 2)
                wl.error(f"{type(e).__name__}: {e}")
                wl.log(traceback.format_exc(), "debug")
                st.set(False, f"{type(e).__name__}: {e}")
            next_poll = time.time() + backoff
        elif w is None or ctl.pause:
            st.write()                                          # keep the status fresh while idle
        ctl.wait(2)
    return 0


class _StatusFile:
    """What `status` answers: health, a one-line detail and whether the watcher is paused (written atomically)."""

    def __init__(self, path: Path):
        self.path, self.healthy, self.detail, self.paused = path, False, "", False

    def set(self, healthy: bool, detail: str):
        self.healthy, self.detail = healthy, detail
        self.write()

    def write(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": time.time(), "healthy": self.healthy, "detail": self.detail[:400],
                                   "paused": self.paused}), encoding="utf-8")
        os.replace(tmp, self.path)


def status() -> int:
    try:
        doc = json.loads(Path(".watcher-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(json.dumps({"healthy": False, "detail": "the watcher has not polled yet"}))
        return 0
    age = time.time() - float(doc.get("t") or 0)
    if age > 900:
        print(json.dumps({"healthy": False, "detail": f"no poll for {age:.0f} s"}))
    else:
        print(json.dumps({"healthy": bool(doc.get("healthy")), "detail": str(doc.get("detail"))[:400],
                          "paused": bool(doc.get("paused"))}))
    return 0


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    op = argv[1] if len(argv) > 1 else ""
    if op == "run":
        return run()
    if op == "status":
        return status()
    sys.stderr.write("usage: watcher.py run|status\n")
    return 64
