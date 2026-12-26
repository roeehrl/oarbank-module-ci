"""End to end without a coordinator: a fake GitHub, the real watcher, the real verbs and an in-memory host that applies
the verbs' effects the way oarbankd does (store writes, campaigns, jobs)."""
import subprocess
import time

import pytest

from fakegithub import FakeGitHub
from oarbank_sdk import module_protocol as mp

from oarbank_ci import github, planner, watcher

CFG = """
version = 1
branches = ["main"]
[[job]]
name = "test"
lane = "linux"
run = "true"
[[job]]
name = "apple"
lane = "macos"
run = "true"
[[job]]
name = "weekly"
lane = "linux"
schedule = "23 7 * * 1"
on = ["schedule"]
run = "true"
"""


class FakeHost:
    def __init__(self):
        self.store: dict = {}
        self.campaigns: dict = {}
        self.jobs: dict = {}

    def store_get(self, collection, key):
        doc = self.store.get((collection, key))
        return {**doc, "_key": key} if doc is not None else None

    def store_query(self, collection, where=None, limit=500):
        out = []
        for (c, k), doc in self.store.items():
            if c == collection and all(doc.get(a) == b for a, b in (where or {}).items()):
                out.append({**doc, "_key": k})
        return out[:limit]

    def settings_get(self, key):
        return None

    def apply(self, effects):
        for e in effects:
            a = e.args
            if e.kind == "store.write":
                self.store[(a["collection"], a["key"])] = dict(a["doc"])
            elif e.kind == "store.delete":
                self.store.pop((a["collection"], a["key"]), None)
            elif e.kind == "campaigns.create":
                assert a["campaign_id"] not in self.campaigns, "campaign created twice"
                self.campaigns[a["campaign_id"]] = {**a, "state": "running"}
            elif e.kind == "campaigns.update":
                self.campaigns[a["campaign_id"]].update({k: v for k, v in a.items() if k != "campaign_id"})
            elif e.kind == "campaigns.cancel":
                self.campaigns[a["campaign_id"]]["state"] = "cancelled"
            elif e.kind == "jobs.enqueue":
                for j in a["jobs"]:
                    self.jobs[j["job_key"]] = {**j, "campaign": a["campaign_id"], "state": "queued"}
            else:
                raise AssertionError(f"unexpected effect {e.kind}")

    def tick(self, campaign_id, now=None):
        jobs = [mp.CampaignJob(job_id=i, job_key=k, state=j["state"], labels=j.get("labels", {}),
                               fields=j.get("fields", {}))
                for i, (k, j) in enumerate(self.jobs.items()) if j["campaign"] == campaign_id]
        c = self.campaigns[campaign_id]
        p = mp.CampaignTickParams(campaign={"campaign_id": campaign_id, "labels": c.get("labels", {}),
                                            "settings": {}}, jobs=jobs, now=now or time.time())
        r = planner.tick(p, self, {})
        self.apply(r.effects)
        return r


@pytest.fixture
def world(tmp_path):
    key = tmp_path / "app.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    gh = FakeGitHub()
    host = FakeHost()
    reports = []
    app = github.App("42", key.read_text(), opener=gh)
    w = watcher.Watcher(app, watcher.Settings(app_id="42"), report=reports.append, log=lambda m: None)

    def deliver():
        events = [mp.WorkloadReportEvent(seq=i, t=time.time(), data=d) for i, d in enumerate(reports)]
        reports.clear()
        if events:
            host.apply(planner.on_report(mp.WorkloadReportParams(workload="watcher", node="n1", events=events)).effects)

    summary, effects = planner.op_effects("start", {}, "owner", host)
    host.apply(effects)
    return gh, host, w, deliver


SHA1, SHA2, SHA3 = "1" * 40, "2" * 40, "3" * 40


def test_private_pr_runs_and_supersedes(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app", private=True)
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    gh.commit("o/app", SHA2, {".oarbank/ci.toml": CFG})
    gh.open_pr("o/app", 5, SHA2)
    w.poll_once()
    # main has no check runs yet, so its head runs too; the PR runs
    assert {r["name"] for r in gh.runs_for("o/app", SHA2)} == {"test", "apple"}
    assert all(r["status"] == "queued" for r in gh.runs_for("o/app", SHA2))
    deliver()
    host.tick(planner.CONTROL)
    commit_campaigns = [c for c in host.campaigns.values() if c["labels"].get("kind") == "commit"]
    assert len(commit_campaigns) == 2
    stages = sorted(j["stage"] for j in host.jobs.values())
    assert stages == ["linux", "linux", "macos", "macos"]
    pr_job = next(j for j in host.jobs.values() if j["spec"]["sha"] == SHA2 and j["spec"]["job"] == "test")
    assert pr_job["spec"]["check_run_id"] and pr_job["priority"] == 30
    # polling again changes nothing
    w.poll_once()
    deliver()
    host.tick(planner.CONTROL)
    assert len(host.campaigns) == 3
    # a new push to the PR supersedes the old commit
    gh.commit("o/app", SHA3, {".oarbank/ci.toml": CFG})
    gh.open_pr("o/app", 5, SHA3)
    w.poll_once()
    assert all(r["conclusion"] == "cancelled" for r in gh.runs_for("o/app", SHA2))
    deliver()
    host.tick(planner.CONTROL)
    old = next(c for c in host.campaigns.values() if c["labels"].get("sha") == SHA2)
    assert old["state"] == "cancelled"


def test_commit_campaign_finishes(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    w.poll_once()
    deliver()
    host.tick(planner.CONTROL)
    cid = next(k for k, c in host.campaigns.items() if c["labels"].get("kind") == "commit")
    for j in host.jobs.values():
        j["state"], j["fields"] = "done", {"conclusion": "success"}
    host.tick(cid)
    assert host.campaigns[cid]["state"] == "done"
    head = host.store_query("heads")[0]
    assert head["state"] == "done" and head["ok"] is True


def test_public_fork_waits_for_approval(world):
    gh, host, w, deliver = world
    gh.add_repo("o/lib", private=False)
    gh.commit("o/lib", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    gh.commit("o/lib", SHA2, {".oarbank/ci.toml": CFG})
    gh.open_pr("o/lib", 9, SHA2, head_repo="stranger/lib", assoc="NONE")
    w.poll_once()
    runs = gh.runs_for("o/lib", SHA2)
    assert [r["name"] for r in runs] == ["approval"] and runs[0]["conclusion"] == "neutral"
    # the main push runs, but its macos job is skipped: public repos never use host sessions
    main_runs = {r["name"]: r for r in gh.runs_for("o/lib", SHA1)}
    assert main_runs["apple"]["conclusion"] == "skipped" and main_runs["test"]["status"] == "queued"
    deliver()
    host.tick(planner.CONTROL)
    waiting = host.store_query("heads", where={"state": "waiting"})
    assert len(waiting) == 1 and not any(j["spec"]["sha"] == SHA2 for j in host.jobs.values())
    # an outsider's /ci approve does nothing; a writer's does
    gh.repos["o/lib"]["comments"].append({"id": 1, "body": "/ci approve", "user": {"login": "stranger"},
                                          "created_at": "2999-01-01T00:00:00Z",
                                          "html_url": "https://github.com/o/lib/pull/9#c1",
                                          "issue_url": "https://api.github.com/repos/o/lib/issues/9"})
    w.poll_once()
    assert [r["name"] for r in gh.runs_for("o/lib", SHA2)] == ["approval"]
    gh.perms[("o/lib", "maint")] = "maintain"
    gh.repos["o/lib"]["comments"].append({"id": 2, "body": "/ci approve", "user": {"login": "maint"},
                                          "created_at": "2999-01-01T00:00:01Z",
                                          "html_url": "https://github.com/o/lib/pull/9#c2",
                                          "issue_url": "https://api.github.com/repos/o/lib/issues/9"})
    w.poll_once()
    names = sorted(r["name"] for r in gh.runs_for("o/lib", SHA2))
    assert names == ["apple", "approval", "test"]
    deliver()
    host.tick(planner.CONTROL)
    assert any(j["spec"]["sha"] == SHA2 and j["spec"]["job"] == "test" for j in host.jobs.values())


def test_bad_config_fails_one_check(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    gh.commit("o/app", SHA2, {".oarbank/ci.toml": "version = 1\n[[job]]\nname='x'\nlane='mars'\nrun='y'"})
    gh.open_pr("o/app", 3, SHA2)
    w.poll_once()
    runs = gh.runs_for("o/app", SHA2)
    assert [(r["name"], r["conclusion"]) for r in runs] == [("config", "failure")]
    deliver()
    host.tick(planner.CONTROL)
    assert not any(j["spec"]["sha"] == SHA2 for j in host.jobs.values())


def test_restart_does_not_rerun(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    w.poll_once()
    n = len(gh.check_runs)
    def report(d):
        assert d["t"] == "schedules", "a head was reported again"   # schedules are idempotent records
    fresh = watcher.Watcher(w.app, w.s, report=report, log=lambda m: None)
    fresh.poll_once()
    assert len(gh.check_runs) == n


def test_schedule_fires_once(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    w.poll_once()
    deliver()
    import datetime as dt
    monday = dt.datetime(2026, 12, 14, 7, 23, 20, tzinfo=dt.timezone.utc).timestamp()
    host.tick(planner.CONTROL, now=monday)
    host.tick(planner.CONTROL, now=monday + 30)
    weekly = [j for j in host.jobs.values() if j["spec"]["job"] == "weekly"]
    assert len(weekly) == 1 and weekly[0]["priority"] == 10


def test_rerun_operation_is_pure_and_new(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    w.poll_once()
    deliver()
    host.tick(planner.CONTROL)
    hid = host.store_query("heads")[0]["_key"]
    a = planner.op_effects("rerun", {"head": hid}, "owner", host)
    b = planner.op_effects("rerun", {"head": hid}, "owner", host)
    assert a == b
    host.apply(a[1])
    before = len(host.jobs)
    host.tick(planner.CONTROL)
    assert len(host.jobs) == before + 2


def test_pr_runs_before_default_branch_has_config(world):
    """A repository tries CI in a pull request: main has no file yet, the PR adds it, the PR runs. Main does not."""
    gh, host, w, deliver = world
    gh.add_repo("o/app", private=True)
    gh.commit("o/app", SHA1, {"README": "x"}, branch="main")
    gh.commit("o/app", SHA2, {".oarbank/ci.toml": CFG})
    gh.open_pr("o/app", 9, SHA2)
    w.poll_once()
    assert gh.runs_for("o/app", SHA1) == []
    assert {r["name"] for r in gh.runs_for("o/app", SHA2)} == {"test", "apple"}
    deliver()
    host.tick(planner.CONTROL)
    assert {j["spec"]["sha"] for j in host.jobs.values()} == {SHA2}


def test_invalid_config_on_default_branch_gets_a_config_check(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app", private=True)
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": "version = 2"}, branch="main")
    w.poll_once()
    assert [(r["name"], r["conclusion"]) for r in gh.runs_for("o/app", SHA1)] == [("config", "failure")]


def test_watcher_says_when_the_app_sees_no_repository(world):
    """An App that was created but never installed polls without errors: the health line must say why nothing runs."""
    gh, _, w, _ = world
    logged = []
    w.log = logged.append
    for full in list(gh.repos):
        del gh.repos[full]
    w.poll_once()
    w.poll_once()
    assert w.repos_seen == 0 and len([m for m in logged if "sees no repositories" in m]) == 1


def test_a_check_is_lost_only_long_after_its_job_started(world):
    gh, host, w, deliver = world
    gh.add_repo("o/app")
    gh.commit("o/app", SHA1, {".oarbank/ci.toml": CFG}, branch="main")
    w.poll_once()
    t0 = time.time()
    runs = {r["name"]: r for r in gh.runs_for("o/app", SHA1)}
    # both jobs waited two hours behind others (their timeout is one hour); one has just started
    runs["test"].update(status="in_progress", started_at=watcher.now_iso(t0 + 7200))
    w.clock = lambda: t0 + 7300
    w.poll_once()
    assert (runs["test"]["status"], runs["apple"]["status"]) == ("in_progress", "queued")
    w.clock = lambda: t0 + 7200 + 3600 + watcher.LOST_GRACE_S + 60
    w.poll_once()
    assert runs["test"]["conclusion"] == "cancelled" and runs["test"]["output"]["title"] == "Lost"
    assert runs["apple"]["status"] == "queued"
    w.clock = lambda: t0 + watcher.QUEUED_MAX_S + 60
    w.poll_once()
    assert runs["apple"]["conclusion"] == "cancelled"
