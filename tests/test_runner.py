"""The runner end to end with the local executor: a real git checkout (from a local "GitHub"), the job's command,
the check run's progress and conclusion on the fake API, and result.json."""
import json
import os
import subprocess
import time

import pytest

from fakegithub import FakeGitHub
from oarbank_ci import github, runner

CFG = """
version = 1
env = { GREETING = "hi" }
[[job]]
name = "ok"
lane = "macos"
run = "test -f hello.txt && echo $GREETING from $OARBANK_CI_JOB && git -C . log -1 --format=%s"
[[job]]
name = "bad"
lane = "macos"
run = "echo 'src/lib.rs:3:1: error: broken'; echo leaking $SECRET_TOKEN; exit 3"
[[job]]
name = "slow"
lane = "macos"
timeout = 2
run = "sleep 30"
"""


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    base = tmp_path / "gh"
    origin = base / "o" / "app.git"
    work = tmp_path / "work-src"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / ".oarbank").mkdir()
    (work / ".oarbank" / "ci.toml").write_text(CFG)
    (work / "hello.txt").write_text("x")
    git("add", ".", cwd=work)
    git("-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "-m", "first commit", cwd=work)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    origin.parent.mkdir(parents=True)
    git("clone", "-q", "--bare", str(work), str(origin), cwd=tmp_path)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)

    key = tmp_path / "app.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    gh = FakeGitHub()
    gh.add_repo("o/app")
    gh.commit("o/app", sha, {".oarbank/ci.toml": CFG}, branch="main")
    monkeypatch.setattr(github, "DEFAULT_OPENER", gh)
    (tmp_path / "secrets.json").write_text(json.dumps({"github_app_key": key.read_text()}))
    (tmp_path / "settings.json").write_text(json.dumps({"github_app_id": "42", "github_git": f"file://{base}"}))
    monkeypatch.setenv("OARBANK_SECRETS_FILE", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("OARBANK_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("OARBANK_CI_LOCAL", "1")
    monkeypatch.setattr(runner, "TAIL_EVERY_S", 0.2)
    return gh, sha, tmp_path


def run_job(tmp_path, gh, sha, job, check_id=None, **payload):
    wd = tmp_path / f"w-{job}"
    wd.mkdir()
    spec = {"stage": "macos", "payload": {"repo": "o/app", "sha": sha, "job": job, "lane": "macos", "ref": "main",
                                          "event": "push", "installation": 7, "check_run_id": check_id, **payload}}
    (wd / "spec.json").write_text(json.dumps(spec))
    code = runner.run(wd / "spec.json", wd, wd / "result.json")
    res = json.loads((wd / "result.json").read_text()) if (wd / "result.json").exists() else None
    return code, res, wd


def test_success(setup):
    gh, sha, tmp = setup
    code, res, wd = run_job(tmp, gh, sha, "ok")
    assert code == 0 and res["payload"]["conclusion"] == "success"
    run = gh.runs_for("o/app", sha)[0]
    assert run["status"] == "completed" and run["conclusion"] == "success"
    assert "hi from ok" in run["output"]["text"] and "first commit" in run["output"]["text"]


def test_failure_redacts_and_annotates(setup, monkeypatch):
    gh, sha, tmp = setup
    monkeypatch.setenv("SECRET_TOKEN", "not-passed-through")
    code, res, wd = run_job(tmp, gh, sha, "bad")
    assert code == 0 and res["payload"]["conclusion"] == "failure" and res["payload"]["exit_code"] == 3
    run = gh.runs_for("o/app", sha)[0]
    assert run["conclusion"] == "failure"
    assert run["output"]["annotations"][0]["path"] == "src/lib.rs"
    assert "not-passed-through" not in run["output"]["text"]       # the job never sees the runner's environment
    assert "ghs_test" not in (wd / "logs" / "job.log").read_text()  # nor any token


def test_timeout(setup):
    gh, sha, tmp = setup
    code, res, _ = run_job(tmp, gh, sha, "slow")
    assert code == 0 and res["payload"]["conclusion"] == "timed_out"


def test_existing_check_run_is_updated(setup):
    gh, sha, tmp = setup
    queued = github.create_check_run(github.Http("t", opener=gh), "o/app", name="ok", head_sha=sha, status="queued")
    run_job(tmp, gh, sha, "ok", check_id=queued["id"])
    assert len(gh.runs_for("o/app", sha)) == 1 and gh.check_runs[queued["id"]]["conclusion"] == "success"


def test_selftest_and_doctor(tmp_path, capsys):
    (tmp_path / "spec.json").write_text(json.dumps({"stage": "selftest", "payload": {"selftest": True}}))
    assert runner.run(tmp_path / "spec.json", tmp_path, tmp_path / "r.json") == 0
    assert json.loads((tmp_path / "r.json").read_text())["payload"]["selftest"] is True
    os.environ.pop("OARBANK_BROKER", None)
    runner.doctor()
    doc = json.loads(capsys.readouterr().out)
    assert {c["name"] for c in doc["checks"]} >= {"python", "selftest"}


def test_a_quiet_job_shows_it_is_alive(monkeypatch, capfd):
    """Oarbank requeues an attempt that is idle and silent for a minute, before the job's own timeout can end it."""
    monkeypatch.setattr(runner, "ALIVE_EVERY_S", 0.05)
    with runner.alive():
        time.sleep(0.4)
    n = capfd.readouterr().out.count(".")
    assert n >= 3
    time.sleep(0.2)
    assert capfd.readouterr().out == ""


@pytest.mark.parametrize("private, name", [(True, "build-1"), (True, ""), (False, "build-1"), (None, "build-1")])
def test_only_private_repositories_see_which_node_ran_the_job(setup, monkeypatch, private, name):
    gh, sha, tmp = setup
    monkeypatch.setattr(runner.socket, "gethostname", lambda: "Some-Mac.local")
    settings = json.loads((tmp / "settings.json").read_text())
    (tmp / "settings.json").write_text(json.dumps({**settings, "node_name": name}))
    seen = []
    real = github.update_check_run

    def update(*a, **kw):
        seen.append(json.dumps(kw.get("output") or {}))
        return real(*a, **kw)
    monkeypatch.setattr(github, "update_check_run", update)
    code, res, _ = run_job(tmp, gh, sha, "ok", **({} if private is None else {"private": private}))
    out = gh.runs_for("o/app", sha)[0]["output"]
    want = name or "Some-Mac"
    assert res["payload"]["node"] == want                       # Oarbank itself always knows
    if private:
        assert out["title"].startswith("Passed in ") and out["title"].endswith(f" on {want}")
    else:
        everything = " ".join(seen)
        assert "build-1" not in everything and "Some-Mac" not in everything
        assert " on " not in out["title"]
