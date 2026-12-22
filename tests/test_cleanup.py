"""Cleanup is the module's job, not the repository's: every job leaves its work directory with only its log, macOS
jobs clean up as their account, and the per-node sweep keeps caches and mirrors within their budget."""
import fcntl
import json
import os
import time

from test_git import git, remote  # noqa: F401  (the fixture)

from oarbank_ci import janitor, runner

GB = 1e9


def _make(path, size=0, age_days=0.0, now=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    t = (now or time.time()) - age_days * 86400
    os.utime(path, (t, t))
    os.utime(path.parent, (t, t))


def test_sweep_bounds_mirrors_and_caches(tmp_path):
    now = time.time()
    data = tmp_path / "data"
    _make(data / "mirrors" / "old.git" / "HEAD", age_days=40, now=now)
    _make(data / "mirrors" / "fresh.git" / "HEAD", age_days=1, now=now)
    _make(data / "cache" / "a" / "f", size=600, age_days=9, now=now)      # least recently used
    _make(data / "cache" / "b" / "f", size=600, age_days=5, now=now)
    _make(data / "cache" / "c" / "f", size=600, age_days=1, now=now)
    _make(data / "cache" / "x.lock", age_days=3, now=now)
    settings = {"cache_max_gb": 1300 / GB, "mirror_keep_days": 30, "min_free_gb": 0}
    rep = janitor.sweep(data, settings, now=now)
    assert not (data / "mirrors" / "old.git").exists() and (data / "mirrors" / "fresh.git").exists()
    assert not (data / "cache" / "a").exists() and (data / "cache" / "b").exists() and (data / "cache" / "c").exists()
    assert not (data / "cache" / "x.lock").exists()
    assert rep["failed"] == [] and any("old.git" in r for r in rep["removed"])
    assert janitor.status(data)["at"] == now
    # at most once an hour, unless forced
    _make(data / "mirrors" / "old2.git" / "HEAD", age_days=40, now=now)
    assert janitor.sweep(data, settings, now=now + 60) is None and (data / "mirrors" / "old2.git").exists()
    assert janitor.sweep(data, settings, now=now + 3700) is not None and not (data / "mirrors" / "old2.git").exists()


def test_sweep_frees_disk_and_handles_read_only_trees(tmp_path, monkeypatch):
    now = time.time()
    data = tmp_path / "data"
    _make(data / "cache" / "a" / "objects" / "f", size=10, age_days=2, now=now)
    os.chmod(data / "cache" / "a" / "objects", 0o500)                   # git and cargo leave read-only trees
    os.utime(data / "cache" / "a", (now - 2 * 86400,) * 2)
    _make(data / "cache" / "b" / "f", size=10, age_days=1, now=now)
    free = iter([1.0, 50.0, 50.0, 50.0, 50.0])
    monkeypatch.setattr(janitor, "_free_gb", lambda p: next(free, 50.0))
    rep = janitor.sweep(data, {"cache_max_gb": 100, "min_free_gb": 30}, now=now)
    assert not (data / "cache" / "a").exists() and (data / "cache" / "b").exists()
    assert "disk short" in rep["removed"][0]


def test_sweep_never_runs_while_a_job_uses_the_data(tmp_path):
    now = time.time()
    data = tmp_path / "data"
    _make(data / "mirrors" / "old.git" / "HEAD", age_days=40, now=now)
    with janitor.in_use(data):
        assert janitor.sweep(data, {}, now=now, force=True) is None
    assert (data / "mirrors" / "old.git").exists()
    # another process holding it (a concurrent job) blocks it the same way
    f = open(data / ".inuse", "a+")
    fcntl.flock(f, fcntl.LOCK_SH)
    try:
        assert janitor.sweep(data, {}, now=now, force=True) is None
    finally:
        f.close()
    assert janitor.sweep(data, {}, now=now, force=True) is not None and not (data / "mirrors" / "old.git").exists()


def _set_run(work, run):
    cfg = work / ".oarbank" / "ci.toml"
    text = cfg.read_text()
    marker = 'run = "test -f hello.txt && echo built $OARBANK_CI_REF"'
    assert marker in text or "# job" in text
    cfg.write_text(text.replace(marker, f"run = {json.dumps(run)}"))
    git("commit", "-qam", "job", cwd=work)
    git("push", "-q", "origin", "HEAD", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def _run(tmp, sha, name):
    wd = tmp / name
    wd.mkdir()
    (wd / "spec.json").write_text(json.dumps({"stage": "git_macos", "payload": {
        "repo": "lib", "source": "lib", "sha": sha, "job": "test", "lane": "macos", "ref": "main", "event": "push"}}))
    assert runner.run(wd / "spec.json", wd, wd / "result.json") == 0
    return wd


def _leftovers(wd):
    return sorted(p.name for p in wd.iterdir() if p.name not in ("logs", "spec.json", "result.json", "log-index.json", "cache"))


def test_every_job_leaves_only_its_log(remote):  # noqa: F811
    work, tmp = remote
    sha = _set_run(work, "mkdir -p junk && echo x > junk/f && echo x > $TMPDIR/t && echo x > $HOME/h && exit 3")
    wd = _run(tmp, sha, "failed")
    assert json.loads((wd / "result.json").read_text())["payload"]["conclusion"] == "failure"
    assert _leftovers(wd) == [] and (wd / "logs" / "job.log").exists()
    # a broken config ends the job early: still cleaned
    (work / ".oarbank" / "ci.toml").write_text("version = 2\n")
    git("commit", "-qam", "break", cwd=work)
    git("push", "-q", "origin", "HEAD", cwd=work)
    wd = _run(tmp, git("rev-parse", "HEAD", cwd=work), "broken")
    assert json.loads((wd / "result.json").read_text())["payload"]["conclusion"] == "failure"
    assert _leftovers(wd) == []


def test_host_session_cleanup_runs_once_as_the_account(tmp_path, monkeypatch):
    from oarbank_sdk import broker
    from oarbank_ci import executors

    calls = []

    def fake_run(argv, cwd=".", env=None, timeout_s=3600, stdin=None, share=None, on_output=None):
        calls.append(argv)
        return broker.SessionResult(exit_code=0, timed_out=False, shared={"data:cache": "/c", "data:mirrors": "/m"})

    monkeypatch.setattr(broker, "available", lambda: True)
    monkeypatch.setattr(broker, "status", lambda timeout_s=30: {"host_session": {"available": True}})
    monkeypatch.setattr(broker, "host_session_run", fake_run)
    ex = executors.HostSessionExecutor(tmp_path, tmp_path / "data")
    runner._EXECUTORS.append(ex)
    ex.cleanup()
    runner._clean_up(tmp_path)                                  # the runner's pass: no second session cleanup
    cleanups = [a for a in calls if a[:2] == ["/bin/bash", "-c"] and a[2] == executors.SESSION_CLEANUP]
    assert len(cleanups) == 1 and runner._EXECUTORS == []
    for needle in ("rm -rf ./src", "/private/tmp", "simctl", "DerivedData", "exit 0"):
        assert needle in executors.SESSION_CLEANUP


def test_session_cleanup_script_runs(tmp_path):
    """The script itself, as a plain user: removes the work dir's checkout and this user's temp files, keeps logs/."""
    import subprocess
    from oarbank_ci import executors
    (tmp_path / "src" / "a").mkdir(parents=True)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "job.log").write_text("keep")
    t = tmp_path / "T"
    (t / "junk").mkdir(parents=True)
    (t / "TemporaryItems" / "NSIRD_swift-build_x").mkdir(parents=True)
    home = tmp_path / "home"
    (home / "Library" / "Caches" / "x").mkdir(parents=True)
    shared = tmp_path / "shared-tmp"
    (shared / "mine").mkdir(parents=True)
    uc = tmp_path / "usercache"
    (uc / "c").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(t), "HOME": str(home), "OARBANK_CI_SHARED_TMP": str(shared),
           "OARBANK_CI_USER_CACHE": str(uc)}
    r = subprocess.run(["/bin/bash", "-c", executors.SESSION_CLEANUP.replace("xcrun", "no-such-xcrun")],
                       cwd=tmp_path, env=env, capture_output=True, timeout=120)
    assert r.returncode == 0
    assert not (tmp_path / "src").exists() and (tmp_path / "logs" / "job.log").read_text() == "keep"
    assert not (t / "junk").exists() and (t / "TemporaryItems").exists()
    assert list((t / "TemporaryItems").iterdir()) == []
    assert not (home / "Library" / "Caches" / "x").exists()
    assert not (shared / "mine").exists() and not (uc / "c").exists()


def test_cleanup_settings_are_node_scoped():
    schema = json.loads((__import__("pathlib").Path(__file__).parent.parent / "schemas" / "settings.schema.json").read_text())
    for k in janitor.DEFAULTS:
        assert schema["properties"][k]["x-oarbank"]["scope"] == "node"
        assert schema["properties"][k]["default"] == janitor.DEFAULTS[k]
