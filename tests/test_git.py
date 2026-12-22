"""Git sources (no GitHub): the setting's parser, the resolve job against a real git server (a local bare repository),
a git job end to end with the local executor, and the coordinator's flow from a poll or a Run now to planned jobs."""
import json
import subprocess

import pytest
from oarbank_sdk import module_protocol as mp
from test_flow import FakeHost

from oarbank_ci import gitsource, planner, runner

CFG = """
version = 1
branches = ["main", "rel/*"]
[[job]]
name = "test"
lane = "macos"
run = "test -f hello.txt && echo built $OARBANK_CI_REF"
[[job]]
name = "lint"
lane = "linux"
run = "true"
[[job]]
name = "nightly"
lane = "linux"
schedule = "0 3 * * *"
on = ["schedule"]
run = "true"
"""


# ---- the setting and the parsers ------------------------------------------------------------------------------------

def test_parse_sources():
    ok, problems = gitsource.parse([
        {"name": "lib", "url": "https://git.example.com/me/lib.git"},
        {"name": "app", "url": "git@git.example.com:me/app.git", "branches": ["main", "rel/*"], "poll_s": 0},
        {"name": "lib", "url": "https://x/y.git"},                    # twice
        {"name": "Bad Name", "url": "https://x/y.git"},
        {"name": "nourl", "url": "not a url"},
        {"name": "fast", "url": "https://x/y.git", "poll_s": 5},
    ])
    assert [s.name for s in ok] == ["lib", "app"]
    assert ok[0].poll_s == 300 and ok[1].poll_s == 0 and ok[1].branches == ("main", "rel/*")
    assert len(problems) == 4
    assert gitsource.parse(None) == ([], []) and gitsource.parse("x")[1]
    assert ok[0].mirror != gitsource.Source("lib", "https://other/lib.git").mirror


def test_credentials_and_redactions():
    assert gitsource.credentials(None) == "" and gitsource.credentials(" None\n") == ""
    c = gitsource.credentials("https://me:tok3n-secret@git.example.com")
    assert c.endswith("\n") and "tok3n-secret" in gitsource.redactions(c)
    env = gitsource.git_env(gitsource.Source("lib", "https://x/y.git"), c)
    assert "tok3n-secret" not in json.dumps(env)                   # base64 in the environment, never plain
    assert "OARBANK_CI_GIT_CREDS" not in gitsource.git_env(gitsource.Source("lib", "https://x/y.git"), "")


def test_parse_ls_and_plan_fetch():
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    log = (f"noise\n::oarci-ls ref: refs/heads/main\tHEAD\n::oarci-ls {a}\tHEAD\n::oarci-ls {a}\trefs/heads/main\n"
           f"::oarci-ls {b}\trefs/heads/rel/1\n::oarci-ls {c}\trefs/heads/wip\n")
    default, heads = gitsource.parse_ls(log)
    assert default == "main" and heads == {"main": a, "rel/1": b, "wip": c}
    fetch, matched = gitsource.plan_fetch(default, heads, [], {})
    assert fetch == ["main"] and matched == {"main": a}             # no patterns yet: the default branch
    fetch, matched = gitsource.plan_fetch(default, heads, ["rel/*"], {"main": a})
    assert fetch == ["rel/1"] and set(matched) == {"main", "rel/1"}
    assert gitsource.plan_fetch(default, heads, [], {}, want_ref="wip")[0] == ["wip"]
    assert gitsource.plan_fetch(default, heads, [], {}, want_ref="nope")[0] == []


def test_parse_cfg():
    import base64
    t = base64.b64encode(b"version = 1\n").decode()
    out = gitsource.parse_cfg(f"::oarci-cfg main {'a' * 40} {t}\n::oarci-cfg x ! fetch-failed\n"
                              f"::oarci-cfg y {'b' * 40} -\n")
    assert out == {"main": ("a" * 40, "version = 1\n"), "x": ("!", None), "y": ("b" * 40, None)}


# ---- the runner against a real git server ---------------------------------------------------------------------------

def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / ".oarbank").mkdir()
    (work / ".oarbank" / "ci.toml").write_text(CFG)
    (work / "hello.txt").write_text("x")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    git("branch", "rel/1", cwd=work)
    git("branch", "wip", cwd=work)
    bare = tmp_path / "lib.git"
    git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    git("remote", "add", "origin", str(bare), cwd=work)
    settings = {"git_sources": [{"name": "lib", "url": f"file://{bare}"}]}
    (tmp_path / "settings.json").write_text(json.dumps(settings))
    (tmp_path / "secrets.json").write_text(json.dumps({"git_credentials": "none"}))
    monkeypatch.setenv("OARBANK_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("OARBANK_SECRETS_FILE", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("OARBANK_CI_LOCAL", "1")
    return work, tmp_path


def resolve(tmp, n, **payload):
    wd = tmp / f"r{n}"
    wd.mkdir()
    (wd / "spec.json").write_text(json.dumps({"stage": "git_resolve",
                                              "payload": {"resolve": True, "source": "lib", **payload}}))
    assert runner.run(wd / "spec.json", wd, wd / "result.json") == 0
    return json.loads((wd / "result.json").read_text())["payload"]


def test_resolve_finds_new_commits(remote):
    work, tmp = remote
    sha = git("rev-parse", "HEAD", cwd=work)
    first = resolve(tmp, 1)
    assert not first.get("error"), first
    assert first["default_branch"] == "main" and first["branches"] == {"main": sha}
    assert first["patterns"] == ["main", "rel/*"]
    assert first["schedules"] == [["nightly", "0 3 * * *", "linux", 3600, 0]]
    [h] = first["heads"]
    assert h["ref"] == "main" and h["sha"] == sha and h["event"] == "push"
    assert [j[0] for j in h["jobs"]] == ["test", "lint"]
    # the patterns from main's file now match rel/1 too; wip never
    second = resolve(tmp, 2, known=first["branches"], patterns=first["patterns"])
    assert [h["ref"] for h in second["heads"]] == ["rel/1"] and set(second["branches"]) == {"main", "rel/1"}
    assert resolve(tmp, 3, known=second["branches"], patterns=first["patterns"])["heads"] == []
    # a new commit on main, and a broken file on rel/1
    (work / "hello.txt").write_text("y")
    git("commit", "-qam", "second", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    git("checkout", "-q", "rel/1", cwd=work)
    (work / ".oarbank" / "ci.toml").write_text("version = 2\n")
    git("commit", "-qam", "break", cwd=work)
    git("push", "-q", "origin", "rel/1", cwd=work)
    fourth = resolve(tmp, 4, known=second["branches"], patterns=first["patterns"])
    by_ref = {h["ref"]: h for h in fourth["heads"]}
    assert by_ref["main"]["sha"] == git("rev-parse", "main", cwd=work)
    assert "version" in by_ref["rel/1"]["config_error"] and by_ref["rel/1"]["jobs"] == []


def test_resolve_manual_and_errors(remote):
    work, tmp = remote
    man = resolve(tmp, 1, manual=True, want_ref="wip", jobs=["lint"])
    [h] = man["heads"]
    assert h["ref"] == "wip" and h["event"] == "manual" and [j[0] for j in h["jobs"]] == ["lint"]
    assert "schedules" not in man                                  # a manual run never changes schedules
    assert "no branch" in resolve(tmp, 2, manual=True, want_ref="nope")["error"]
    s = json.loads((tmp / "settings.json").read_text())
    s["git_sources"][0]["url"] = f"file://{tmp}/missing.git"
    (tmp / "settings.json").write_text(json.dumps(s))
    assert "cannot list" in resolve(tmp, 3)["error"]


def test_git_job_end_to_end(remote):
    work, tmp = remote
    (tmp / "secrets.json").write_text(json.dumps({"git_credentials": "https://me:s3cret-token@git.example.com"}))
    sha = git("rev-parse", "HEAD", cwd=work)
    wd = tmp / "job"
    wd.mkdir()
    (wd / "spec.json").write_text(json.dumps({"stage": "git_macos", "payload": {
        "repo": "lib", "source": "lib", "sha": sha, "job": "test", "lane": "macos", "ref": "main", "event": "push"}}))
    assert runner.run(wd / "spec.json", wd, wd / "result.json") == 0
    res = json.loads((wd / "result.json").read_text())["payload"]
    assert res["conclusion"] == "success" and "built main" in res["log_tail"]
    assert "s3cret-token" not in (wd / "logs" / "job.log").read_text()


# ---- the coordinator: poll and Run now -> resolve -> heads -> jobs --------------------------------------------------

SETTINGS = {"git_sources": [{"name": "lib", "url": "https://git.example.com/me/lib.git", "poll_s": 300}]}


class Host(FakeHost):
    def settings_get(self, key):
        return SETTINGS.get(key)

    def run_tick(self, cid, now, results=None):
        jobs = [mp.CampaignJob(job_id=i, job_key=k, state=j["state"], labels=j.get("labels", {}),
                               fields=j.get("fields", {}),
                               result=mp.CampaignResult(payload=(results or {})[k]) if k in (results or {}) else None)
                for i, (k, j) in enumerate(self.jobs.items()) if j["campaign"] == cid]
        c = self.campaigns[cid]
        p = mp.CampaignTickParams(campaign={"campaign_id": cid, "labels": c.get("labels", {}), "settings": {}},
                                  jobs=jobs, now=now)
        r = planner.tick(p, self, SETTINGS)
        self.apply(r.effects)
        return r


def finish_resolve(host, now, payload):
    [(key, job)] = [(k, j) for k, j in host.jobs.items() if j.get("stage", "").startswith("git_resolve")
                    and j["state"] == "queued"]
    job["state"] = "done"
    return host.run_tick(job["campaign"], now, {key: {"resolve": True, "source": "lib", **payload}})


A, B = "a" * 40, "b" * 40


def test_poll_resolve_plan():
    host = Host()
    host.apply(planner.op_effects("start", {}, "owner", host)[1])
    t = 1_000_000.0
    host.run_tick(planner.CONTROL, t)
    [rj] = [j for j in host.jobs.values() if j["stage"] == "git_resolve"]
    assert rj["spec"]["source"] == "lib" and rj["spec"]["known"] == {}
    host.run_tick(planner.CONTROL, t + 10)                        # one open resolve per source
    assert sum(j["stage"] == "git_resolve" for j in host.jobs.values()) == 1
    finish_resolve(host, t + 20, {"default_branch": "main", "branches": {"main": A}, "patterns": ["main"],
                                  "schedules": [["nightly", "0 3 * * *", "linux", 3600, 0]],
                                  "heads": [{"ref": "main", "sha": A, "event": "push", "jobs": [
                                      ["test", "macos", 1800, 0, 0, 0], ["lint", "linux", 600, 1, 0, 0]]}]})
    src = host.store_get("sources", "lib")
    assert src["branches"] == {"main": A} and not src["resolving"] and src["last_error"] == ""
    assert len(host.store_query("schedules", where={"source": "lib"})) == 1
    host.run_tick(planner.CONTROL, t + 30)
    stages = sorted(j["stage"] for j in host.jobs.values() if not j["stage"].startswith("git_resolve"))
    assert stages == ["git_linux_quiet", "git_macos"]
    job = next(j for j in host.jobs.values() if j["stage"] == "git_macos")
    assert job["spec"]["source"] == "lib" and job["spec"]["check_run_id"] is None
    # the next poll passes what is known; a new commit supersedes the old one
    host.run_tick(planner.CONTROL, t + 400)
    rj = [j for j in host.jobs.values() if j["stage"] == "git_resolve" and j["state"] == "queued"][0]
    assert rj["spec"]["known"] == {"main": A} and rj["spec"]["patterns"] == ["main"]
    finish_resolve(host, t + 410, {"default_branch": "main", "branches": {"main": B}, "patterns": ["main"],
                                   "schedules": [], "heads": [{"ref": "main", "sha": B, "event": "push",
                                                               "jobs": [["test", "macos", 1800, 0, 0, 0]]}]})
    assert host.store_query("schedules", where={"source": "lib"}) == []   # removed from the file: removed here
    host.run_tick(planner.CONTROL, t + 420)
    states = {d["sha"]: d["state"] for d in host.store_query("heads")}
    assert states == {A: "superseded", B: "queued"}


def test_run_now_and_errors():
    host = Host()
    host.apply(planner.op_effects("start", {}, "owner", host)[1])
    with pytest.raises(ValueError):
        planner.op_effects("run", {"source": "other"}, "owner", host)
    summary, effects = planner.op_effects("run", {"source": "lib", "ref": "wip", "jobs": ["lint"]}, "owner", host)
    assert "wip" in summary
    host.apply(effects)
    assert planner.op_effects("run", {"source": "lib", "ref": "wip", "jobs": ["lint"]}, "owner", host)[1] == []
    t = 2_000_000.0
    host.run_tick(planner.CONTROL, t)
    rj = next(j for j in host.jobs.values() if j["stage"] == "git_resolve")
    assert rj["spec"]["manual"] and rj["spec"]["want_ref"] == "wip" and rj["spec"]["jobs"] == ["lint"]
    finish_resolve(host, t + 5, {"default_branch": "main", "branches": {}, "heads": [
        {"ref": "wip", "sha": A, "event": "manual", "jobs": [["lint", "linux", 600, 0, 0, 0]]}]})
    [req] = host.store_query("requests")
    assert req["state"] == "done"
    [head] = host.store_query("heads")
    assert head["event"] == "manual" and head["nonce"] == req["nonce"] and head["requested_by"] == "owner"
    # run it again: a new request count, a new head
    host.apply(planner.op_effects("run", {"source": "lib", "ref": "wip", "jobs": ["lint"]}, "owner", host)[1])
    host.run_tick(planner.CONTROL, t + 10)
    r = finish_resolve(host, t + 15, {"error": "cannot list the branches: auth failed"})
    assert "auth failed" in r.message
    assert host.store_get("sources", "lib")["last_error"].startswith("cannot list")
    assert host.store_query("requests")[0]["state"] == "failed"


def test_evaluate_resolve():
    ok = planner.evaluate(mp.ResultEvaluateParams.model_construct(result={"payload": {"resolve": True, "heads": []}}))
    bad = planner.evaluate(mp.ResultEvaluateParams.model_construct(result={"payload": {"resolve": True,
                                                                                       "error": "x"}}))
    assert ok.verdict == bad.verdict == "accept"
    assert ok.fields["conclusion"] == "success" and bad.fields["conclusion"] == "failure"
    assert ok.fields["passed"] == 0.0                              # resolves never count as passed CI jobs


def test_removed_source_schedules_stop():
    host = Host()
    host.store[("schedules", "k")] = {"repo": "gone", "source": "gone", "job": "n", "expr": "* * * * *",
                                      "lane": "linux", "timeout_s": 60, "quiet": 0, "ref": "main", "sha": A,
                                      "private": True, "installation": 0}
    assert planner.due_schedules(host, 2_000_000.0, SETTINGS) == []
    assert len(planner.due_schedules(host, 2_000_000.0, {"git_sources": [
        {"name": "gone", "url": "https://x/y.git"}]})) == 1


def test_a_lost_resolve_frees_its_run_now_request():
    """A cancelled resolve campaign is never ticked again: its request must not block Run now forever."""
    host = Host()
    host.apply(planner.op_effects("start", {}, "owner", host)[1])
    t = 1_000_000.0
    run = {"source": "lib", "ref": "main"}
    host.apply(planner.op_effects("run", run, "owner", host)[1])
    host.run_tick(planner.CONTROL, t)
    [req] = host.store_query("requests")
    assert req["state"] == "resolving" and req["since"] == t
    assert planner.op_effects("run", run, "owner", host)[0] == "lib is already queued to run"
    # the resolve campaign is cancelled: nothing reports back; the control tick expires the request
    host.run_tick(planner.CONTROL, t + planner.RESOLVE_STALE_S - 1)
    assert host.store_query("requests")[0]["state"] == "resolving"
    host.run_tick(planner.CONTROL, t + planner.RESOLVE_STALE_S)
    [req] = host.store_query("requests")
    assert req["state"] == "failed" and "never reported back" in req["detail"]
    assert planner.op_effects("run", run, "owner", host)[0].startswith("Run lib@main")
    # a request left "resolving" by 0.3.2 or earlier (no `since`) gets one, then expires the same way
    key = req["_key"]
    host.store[("requests", key)] = {k: v for k, v in req.items() if k not in ("_key", "since", "detail")} | {
        "state": "resolving"}
    host.run_tick(planner.CONTROL, t + 5000)
    assert host.store_get("requests", key)["since"] == t + 5000
    host.run_tick(planner.CONTROL, t + 5000 + planner.RESOLVE_STALE_S)
    assert host.store_get("requests", key)["state"] == "failed"


def test_a_failed_job_keeps_its_log_on_the_commit():
    """A job that did not pass: its log's end reaches the commit's head doc (the console's only view of a git job)."""
    ev = planner.evaluate(mp.ResultEvaluateParams(spec={}, result={"payload": {
        "conclusion": "failure", "seconds": 3, "node": "n", "log_tail": "x" * 20000 + "error: boom"}}))
    assert ev.fields["log_tail"].endswith("error: boom") and len(ev.fields["log_tail"]) == planner.LOG_KEEP
    host = Host()
    host.store[("heads", "h1")] = {"repo": "lib", "sha": A, "state": "queued"}
    host.campaigns["c1"] = {"campaign_id": "c1", "labels": {"kind": "commit", "head": "h1"}}
    assert ev.fields["exit_code"] == -1
    host.jobs["k1"] = {"campaign": "c1", "state": "done", "labels": {"job": "build"},
                       "fields": {"conclusion": "failure", "log_tail": ev.fields["log_tail"], "exit_code": 137}}
    host.jobs["k2"] = {"campaign": "c1", "state": "done", "labels": {"job": "lint"},
                       "fields": {"conclusion": "success", "log_tail": "fine"}}
    host.jobs["k3"] = {"campaign": "c1", "state": "done", "labels": {"job": "old"}, "fields": {"conclusion": "failure"}}
    host.run_tick("c1", 100.0, {"k3": {"conclusion": "failure", "log_tail": "from the result"}})
    head = host.store_get("heads", "h1")
    assert head["ok"] is False and head["results"] == {"build": "failure", "lint": "success", "old": "failure"}
    assert head["logs"]["build"].endswith("error: boom\n[exit code 137]")
    assert len(head["logs"]["build"]) == planner.HEAD_LOG_KEEP
    assert "lint" not in head["logs"] and head["logs"]["old"] == "from the result"
