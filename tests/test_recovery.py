"""Jobs host protection pauses, or stops and runs again: the shared git mirror recovers from a fetch killed halfway,
jobs on one node take turns on it, and a frozen job finishes after it resumes and reports how long it was held."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from oarbank_ci.executors import CHECKOUT_SCRIPT, LocalExecutor


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / "hello.txt").write_text("x")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    bare = tmp_path / "lib.git"
    git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    return bare, git("rev-parse", "HEAD", cwd=work), tmp_path


def checkout(bare, sha, tmp, name, cache):
    wd = tmp / name
    (wd / "tmp").mkdir(parents=True)
    ex = LocalExecutor(wd, cache)
    env = {**ex.env_base(), "OARBANK_CI_GIT_URL": f"file://{bare}", "OARBANK_CI_MIRROR": "lib",
           "OARBANK_CI_REPO": "lib", "OARBANK_CI_SHA": sha}
    log = wd / "checkout.log"
    r = ex.checkout(env, log, timeout_s=120)
    return r.exit_code, log.read_text(), wd


def test_mirror_recovers_from_a_fetch_killed_halfway(repo):
    bare, sha, tmp = repo
    cache = tmp / "cache"
    assert checkout(bare, sha, tmp, "a", cache)[0] == 0
    m = cache / "mirrors" / "lib.git"
    # what a job stopped mid-fetch leaves: git's lock files and our own lock, no longer touched by its heartbeat
    (m / "packed-refs.lock").write_text("")
    (m / "shallow.lock").write_text("")
    (m / "refs" / "heads" / "main.lock").write_text("")
    lock = cache / "mirrors" / "lib.git.lock.d"
    lock.mkdir()
    old = time.time() - 3600
    os.utime(lock, (old, old))
    code, log, wd = checkout(bare, sha, tmp, "b", cache)
    assert code == 0, log
    assert "stale lock" in log and (wd / "src" / "hello.txt").exists()
    assert not list(m.rglob("*.lock")) and not lock.exists()


def test_unreadable_mirror_is_rebuilt(repo):
    bare, sha, tmp = repo
    cache = tmp / "cache"
    m = cache / "mirrors" / "lib.git"
    m.mkdir(parents=True)
    (m / "HEAD").write_text("garbage")                # a `git init` killed halfway
    code, log, _ = checkout(bare, sha, tmp, "a", cache)
    assert code == 0, log
    assert "rebuilding" in log


def test_jobs_take_turns_on_the_mirror(repo):
    bare, sha, tmp = repo
    cache = tmp / "cache"
    lock = cache / "mirrors" / "lib.git.lock.d"
    lock.mkdir(parents=True)                           # a live holder (a job paused mid-fetch, say)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=checkout(bare, sha, tmp, "a", cache)))
    t.start()
    time.sleep(3)
    assert t.is_alive()                                # it waits rather than breaking the holder's fetch
    lock.rmdir()                                       # the holder resumes and finishes
    t.join(60)
    code, log, _ = out["r"]
    assert code == 0 and "waiting for another job" in log, log
    rs = []
    ts = [threading.Thread(target=lambda n=n: rs.append(checkout(bare, sha, tmp, f"p{n}", cache)[0])) for n in range(3)]
    for th in ts:
        th.start()
    for th in ts:
        th.join(120)
    assert rs == [0, 0, 0]


def test_held_clock_measures_a_freeze(tmp_path):
    code = ("import time\nfrom oarbank_ci.runner import HeldClock\nh = HeldClock().start()\ntime.sleep(10)\n"
            "print(h.stop(), h.holds)")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                         cwd=Path(__file__).resolve().parents[1])
    time.sleep(1.5)
    os.kill(p.pid, signal.SIGSTOP)
    time.sleep(7)
    os.kill(p.pid, signal.SIGCONT)
    held, holds = p.communicate(timeout=30)[0].split()
    assert 6 <= float(held) <= 15 and int(holds) >= 1     # a loaded machine can add a late tick


CFG = """
version = 1
branches = ["main"]
[[job]]
name = "slow"
lane = "macos"
run = "sleep 6 && test -f hello.txt && echo done-after-pause"
"""


def test_frozen_job_resumes_and_reports_the_hold(tmp_path):
    """Host protection pauses a job by stopping every process of it; on resume it finishes and says it was held."""
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / ".oarbank").mkdir()
    (work / ".oarbank" / "ci.toml").write_text(CFG)
    (work / "hello.txt").write_text("x")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    bare = tmp_path / "lib.git"
    git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    (tmp_path / "settings.json").write_text(json.dumps({"git_sources": [{"name": "lib", "url": f"file://{bare}"}]}))
    (tmp_path / "secrets.json").write_text(json.dumps({"git_credentials": "none"}))
    wd = tmp_path / "job"
    wd.mkdir()
    (wd / "spec.json").write_text(json.dumps({"stage": "git_macos", "payload": {
        "repo": "lib", "source": "lib", "sha": git("rev-parse", "HEAD", cwd=work), "job": "slow", "lane": "macos",
        "ref": "main", "event": "push"}}))
    env = {**os.environ, "OARBANK_SETTINGS_FILE": str(tmp_path / "settings.json"),
           "OARBANK_SECRETS_FILE": str(tmp_path / "secrets.json"), "OARBANK_CI_LOCAL": "1"}
    code = ("import sys\nfrom pathlib import Path\nfrom oarbank_ci import runner\n"
            "w = Path(sys.argv[1])\nsys.exit(runner.run(w / 'spec.json', w, w / 'result.json'))")
    p = subprocess.Popen([sys.executable, "-c", code, str(wd)], env=env, start_new_session=True,
                         cwd=Path(__file__).resolve().parents[1])
    deadline = time.time() + 30                         # into the job (its log exists once the hold clock runs)
    while not (wd / "logs" / "job.log").exists() and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(2)                                       # into the job's `sleep 6`
    os.killpg(p.pid, signal.SIGSTOP)                    # the whole job, as the agent pauses it
    time.sleep(7)
    os.killpg(p.pid, signal.SIGCONT)
    assert p.wait(timeout=60) == 0
    res = json.loads((wd / "result.json").read_text())["payload"]
    assert res["conclusion"] == "success" and "done-after-pause" in res["log_tail"]
    assert 6 <= res["held_s"] <= 15 and res["holds"] >= 1   # a loaded machine can add a late tick
