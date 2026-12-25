"""A node that keeps failing to run a job gives up on it; and the checkout works in a folder it may not remove."""
import json
import os

import pytest

from oarbank_ci import executors, retries, runner
from test_cleanup import _run
from test_git import git, remote  # noqa: F401  (the fixture)

P = {"repo": "o/a", "sha": "a" * 40, "job": "t"}


def test_a_lasting_problem_ends(tmp_path):
    t = [retries.give_up(tmp_path, P, "ci/broker_x", now=1e9 + 10 * i) for i in range(200)]
    first = next(i for i, x in enumerate(t) if x)
    assert first == retries.FOR_S // 10 and "tried 181 times in 30 min" in t[first]
    assert t[first + 1] is None                                  # a rerun starts from zero


def test_few_slow_tries_are_not_enough(tmp_path):
    assert [bool(retries.give_up(tmp_path, P, "ci/x", now=1e9 + 3600 * i)) for i in range(5)] == [False] * 4 + [True]


def test_a_busy_node_never_ends_a_job(tmp_path):
    for i in range(50):
        assert retries.give_up(tmp_path, P, "ci/host_session_unavailable", now=1e9 + 3600 * i) is None


def test_other_jobs_and_old_runs_do_not_count(tmp_path):
    for i in range(2):
        assert retries.give_up(tmp_path, P, "ci/checkout_failed", now=1e9) is None
    assert retries.give_up(tmp_path, {**P, "job": "u"}, "ci/checkout_failed", now=1e9) is None
    assert retries.give_up(tmp_path, P, "ci/checkout_failed", now=1e9 + retries.STALE_S + 1) is None
    retries.forget(tmp_path, P)
    assert retries.give_up(tmp_path, P, "ci/checkout_failed", now=1e9 + retries.STALE_S + 2) is None


def test_a_checkout_that_cannot_work_fails_the_job(tmp_path, monkeypatch, remote):  # noqa: F811
    work, tmp = remote
    monkeypatch.setattr(executors.LocalExecutor, "checkout", lambda self, e, log, t=0: (
        log.write_text("rm: cannot remove '/w/src'"), executors.StepResult(1, 0.1))[1])
    monkeypatch.setattr(runner, "_data_dir", lambda wd: tmp_path / "node-data")
    sha = git("rev-parse", "HEAD", cwd=work)
    for n in range(2):
        with pytest.raises(AssertionError):                      # exit 75: Oarbank queues it again
            _run(tmp, sha, f"try{n}")
    r = json.loads((_run(tmp, sha, "last") / "result.json").read_text())["payload"]
    assert r["conclusion"] == "failure" and "tried 3 times" in r["log_tail"] and "/w/src" in r["log_tail"]


def test_checkout_keeps_the_source_folder(tmp_path, remote):  # noqa: F811
    """In a container the folder is a mount: it can be emptied, not removed."""
    work, tmp = remote
    wd = tmp_path / "job"
    (wd / "src" / "old").mkdir(parents=True)
    (wd / "src" / ".hidden").write_text("x")
    before = os.stat(wd / "src").st_ino
    ex = executors.LocalExecutor(wd, tmp_path / "cache")
    r = ex.checkout({"OARBANK_CI_GIT_URL": f"file://{work}", "OARBANK_CI_REPO": "lib",
                     "OARBANK_CI_SHA": git("rev-parse", "HEAD", cwd=work)}, wd / "log")
    assert r.exit_code == 0, (wd / "log").read_text()
    assert os.stat(wd / "src").st_ino == before
    assert not (wd / "src" / "old").exists() and not (wd / "src" / ".hidden").exists()
    assert (wd / "src" / ".git").is_dir()
