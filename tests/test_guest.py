"""Jobs with a `guest_run`: built in the session, then tested in a fresh macOS guest (Oarbank core 2.14)."""
import json
import sys

import pytest
from test_cleanup import _leftovers, _run
from test_git import git, remote  # noqa: F401  (the fixture)

from oarbank_ci import config, executors, planner

BASE = 'version = 1\n[[job]]\nname = "ui"\nlane = "{lane}"\nrun = "make"\nguest_run = "make test"\n{more}'


def test_guest_run_config():
    j = config.parse(BASE.format(lane="macos", more='timeout = "90m"')).jobs[0]
    assert j.guest_run == "make test" and j.compact()[3] == 2
    for lane, more, want in (("linux", "", "only for lane"), ("vm", "", "only for lane"),
                             ("macos", 'quiet = true\ntimeout = "10m"', "not with quiet"),
                             ("macos", 'timeout = "3h"', "at most 110 minutes")):
        with pytest.raises(config.ConfigError, match=want):
            config.parse(BASE.format(lane=lane, more=more))
    with pytest.raises(config.ConfigError, match="guest_run: a shell command"):
        config.parse(BASE.replace('"make test"', '" "').format(lane="macos", more=""))


@pytest.mark.parametrize("source", ["", "lib"])
def test_only_guest_jobs_reserve_a_guest(source):
    import tomllib
    head = {"repo": "o/a", "sha": "a" * 40, "ref": "main", "pr": None, "event": "push", "private": True,
            "installation": 1, "checks": {}, "nonce": "", "head_repo": "o/a", "source": source,
            "jobs": [["ui", "macos", 6600, 2, 0, 0], ["m", "macos", 600, 0, 0, 0], ["q", "macos", 600, 1, 0, 0]]}
    jobs = {j["spec"]["job"]: j for e in planner.plan_head("h" * 32, head, {}) if e.kind == "jobs.enqueue"
            for j in e.args["jobs"]}
    pre = "git_" if source else ""
    assert {k: j["stage"] for k, j in jobs.items()} == {"ui": pre + "macos_guest", "m": pre + "macos",
                                                        "q": pre + "macos_quiet"}
    stages = {s["name"]: s for s in tomllib.load(open("oarbank-module.toml", "rb"))["stages"]}
    assert jobs["ui"]["timeout_s"] <= stages[pre + "macos_guest"]["timeout_s"]
    assert {n for n, s in stages.items() if "macos_guest" in s["requires"].get("pools", {})} \
        == {"macos_guest", "git_macos_guest"}


def _guest_job(work, run, guest_run):
    (work / ".oarbank" / "ci.toml").write_text(
        f'version = 1\n[[job]]\nname = "test"\nlane = "macos"\nrun = {json.dumps(run)}\nguest_run = {json.dumps(guest_run)}\n')
    git("commit", "-qam", "guest", cwd=work)
    git("push", "-q", "origin", "HEAD", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def _conclusion(wd):
    return json.loads((wd / "result.json").read_text())["payload"]["conclusion"]


def test_the_guest_half_runs_after_a_good_build(remote):  # noqa: F811
    work, tmp = remote
    wd = _run(tmp, _guest_job(work, "echo product > built", "cat built && echo x > $OARBANK_OUT/r"), "pass")
    assert _conclusion(wd) == "success" and "product" in (wd / "logs" / "job.log").read_text()
    assert _leftovers(wd) == []
    wd = _run(tmp, _guest_job(work, "true", "echo in-guest; exit 4"), "guestfail")
    assert _conclusion(wd) == "failure" and "in-guest" in (wd / "logs" / "job.log").read_text()
    wd = _run(tmp, _guest_job(work, "exit 3", "echo in-guest"), "buildfail")
    log = (wd / "logs" / "job.log").read_text()
    assert _conclusion(wd) == "failure" and "\nin-guest" not in log


@pytest.fixture
def ref(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("host sessions are macOS only")
    import tempfile
    from pathlib import Path

    from oarbank_sdk import broker
    from oarbank_sdk.hostsession_ref import RefBroker
    made = []
    with tempfile.TemporaryDirectory(dir="/tmp") as d:           # a unix socket path must stay short
        work, data = Path(d) / "w", Path(d) / "d"
        (work / "logs").mkdir(parents=True)
        (work / "src").mkdir()
        for n in ("cache", "mirrors"):
            (data / n).mkdir(parents=True)

        def start(**kw):
            r = RefBroker(work, data, **{"guests": ["xcode"], "guest_slot": True, **kw}).start()
            made.append(r)
            monkeypatch.setenv(broker.ENV, r.endpoint)
            return executors.HostSessionExecutor(work, data), work, work / "logs" / "job.log"
        yield start
        for r in made:
            r.close()


def test_guest_against_the_reference_broker(ref):
    ex, work, log = ref()
    assert ex.run("echo hi > $OARBANK_CI_SRC/built", {}, log, 60).exit_code == 0
    script = executors.job_script([], 'cat built; echo "dev=[$DEVELOPER_DIR] v=$V"; echo err >&2; echo n > new; exit 5')
    r = ex.run_guest(script, {"V": "1", "DEVELOPER_DIR": "/node/Xcode"}, log, 60)
    text = log.read_text()
    assert r.exit_code == 5 and "\nhi\n" in text and "v=1" in text and "\nerr\n" in text
    assert "/node/Xcode" not in text and "::: guest: macOS" in text
    assert not (work / "src" / "new").exists()                   # nothing comes back from the guest's copy
    assert ex.run_guest("sleep 30", {}, log, 1).exit_code is None


def test_a_stage_without_a_guest_is_not_a_node_problem(ref):
    ex, _, log = ref(guest_slot=False)
    with pytest.raises(executors.NotGranted, match="guest_not_granted"):
        ex.run_guest("true", {}, log, 10)


def test_a_job_that_may_not_use_a_guest_fails_once(remote, monkeypatch):  # noqa: F811
    """0.4.0 requeued it without end when an older module version had planned the job for another stage."""
    work, tmp = remote
    sha = _guest_job(work, "true", "true")

    def refuse(exc):
        def run_guest(*a, **k):
            raise exc("ci/x", "no guest here")
        monkeypatch.setattr(executors.LocalExecutor, "run_guest", run_guest)
    refuse(executors.NotGranted)
    wd = _run(tmp, sha, "refused")
    assert _conclusion(wd) == "failure" and "no guest here" in (wd / "result.json").read_text()
    assert _leftovers(wd) == []
    refuse(executors.InfraError)                                 # a node's problem still goes back to the queue
    with pytest.raises(AssertionError):                          # _run expects exit 0
        _run(tmp, sha, "requeued")
    assert json.loads((tmp / "requeued" / "failure.json").read_text())["fault"] == "transient"


def test_failed_logs_share_the_commit_document():
    """One failed job keeps a long tail; many share the room, so the document stays within the store's limit."""
    from types import SimpleNamespace as NS

    def logs_of(n):
        jobs = [NS(state="done", job_key=f"k{i}", labels={"job": f"j{i}"}, result=None, failure=None,
                   fields={"conclusion": "failure", "log_tail": "x" * 20000 + "END", "exit_code": 1}) for i in range(n)]
        host = NS(store_get=lambda c, k: {"state": "queued"} if c == "heads" else None, store_query=lambda *a, **k: [])
        p = NS(jobs=jobs, campaign={"campaign_id": "c1", "labels": {"head": "h1"}}, now=1.0)
        r = planner.commit_tick(p, host)
        return next(e.args["doc"]["logs"] for e in r.effects if e.kind == "store.write" and "logs" in e.args["doc"])

    one, many = logs_of(1), logs_of(64)
    assert len(one["j0"]) == planner.HEAD_LOG_KEEP and one["j0"].endswith("END\n[exit code 1]")
    assert len(many) == 64 and sum(map(len, many.values())) <= planner.HEAD_LOGS_MAX
