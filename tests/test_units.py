import base64
import datetime as dt
import json
import subprocess

import pytest

from oarbank_ci import config, cron, logs, policy, profiles, rsa, selftest

GOOD = """
version = 1
branches = ["main"]
profiles = ["rust"]

[[job]]
name = "test"
lane = "linux"
run = "cargo test"
timeout = "40m"

[[job]]
name = "weekly"
lane = "vm"
schedule = "23 7 * * 1"
on = ["schedule"]
run = "ci/drift.sh"
"""


def test_config_parses():
    c = config.parse(GOOD)
    assert [j.name for j in c.jobs] == ["test", "weekly"]
    assert c.jobs[0].timeout_s == 2400
    assert [j.name for j in c.jobs_for("pull_request")] == ["test"]
    assert [j.name for j in c.jobs_for("schedule")] == ["weekly"]


@pytest.mark.parametrize("text, needle", [
    ("version = 2\n[[job]]\nname='a'\nlane='linux'\nrun='x'", "version"),
    ("version = 1\n[[job]]\nname='A'\nlane='linux'\nrun='x'", "name"),
    ("version = 1\n[[job]]\nname='a'\nlane='windows'\nrun='x'", "lane"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\ntimeout='9h'", "timeout"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\nbogus=1", "unknown key"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\nxcode='27'", "xcode"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\nenv={PATH='/x'}", "env.PATH"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\nschedule='61 * * * *'\non=['schedule']", "schedule"),
    ("version = 1\n[[job]]\nname='a'\nlane='linux'\nrun='x'\n[[job]]\nname='a'\nlane='linux'\nrun='y'", "twice"),
    ("not toml [", "TOML"),
])
def test_config_rejects(text, needle):
    with pytest.raises(config.ConfigError) as e:
        config.parse(text)
    assert needle in str(e.value)


def test_cron():
    mon = dt.datetime(2026, 12, 14, 7, 23, tzinfo=dt.timezone.utc)
    assert cron.matches("23 7 * * 1", mon) and cron.matches("23 7 * * mon", mon)
    assert not cron.matches("23 7 * * tue", mon)
    assert cron.matches("*/15 * * * *", mon.replace(minute=45))
    assert cron.due("23 7 * * 1", None, mon.timestamp() + 30) == mon.timestamp()
    assert cron.due("23 7 * * 1", None, mon.timestamp() + 120) is None          # first look: no backlog
    assert cron.due("23 7 * * 1", mon.timestamp() - 86400, mon.timestamp() + 3600) == mon.timestamp()
    assert cron.due("23 7 * * 1", mon.timestamp(), mon.timestamp() + 3600) is None
    for bad in ["* * * *", "60 * * * *", "* * * * 8", "*/0 * * * *"]:
        with pytest.raises(ValueError):
            cron.parse(bad)


def test_policy():
    H = policy.Head
    assert policy.decide(H("o/r", True, "a" * 40, "pull_request", "f", 1, "x/r", "NONE")).run
    fork = policy.decide(H("o/r", False, "a" * 40, "pull_request", "f", 1, "x/r", "OWNER"))
    assert not fork.run and fork.needs_approval and "fork" in fork.reason
    assert policy.decide(H("o/r", False, "a" * 40, "pull_request", "f", 1, "o/r", "COLLABORATOR")).run
    assert not policy.decide(H("o/r", False, "a" * 40, "pull_request", "f", 1, "o/r", "COLLABORATOR"), "approval").run
    assert not policy.decide(H("o/r", False, "a" * 40, "pull_request", "f", 1, "o/r", "CONTRIBUTOR")).run
    assert policy.decide(H("o/r", False, "a" * 40, "push", "main")).run
    assert not policy.lane_allowed(False, "macos") and policy.lane_allowed(True, "macos")


def test_profiles():
    p = profiles.resolve(["rust-apple"])
    assert p["image"] == "rust" and len(p["host_setup"]) == 2 and "OARBANK_CI_RUST_TARGETS" in p["env"]
    with pytest.raises(ValueError):
        profiles.resolve(["nope"])
    custom = profiles.resolve(["mine"], {"mine": {"extends": "node", "env": {"X": "1"}}})
    assert custom["image"] == "node" and custom["env"] == {"X": "1"}


def test_logs():
    text = ("\x1b[31merror[E0308]\x1b[0m: mismatched types\n  --> src/main.rs:4:5\n"
            "/w/src/Sources/A.swift:10:3: error: cannot find 'x'\n"
            "/elsewhere/B.swift:1:1: warning: outside\n"
            "e: file:///w/src/app/Main.kt:12:5 Unresolved reference: foo\n"
            "token ghs_SECRETVALUE leaked\n")
    ann = logs.annotations(text, ["/w/src"])
    assert {(a["path"], a["start_line"]) for a in ann} == {("src/main.rs", 4), ("Sources/A.swift", 10),
                                                          ("app/Main.kt", 12)}
    assert logs.Redactor(["ghs_SECRETVALUE"])(text).count("***") == 1


def test_rsa_matches_openssl(tmp_path):
    key = tmp_path / "k.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    msg = tmp_path / "m"
    msg.write_bytes(b"header.payload")
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key), str(msg)], check=True,
                         capture_output=True).stdout
    assert rsa.load_pem(key.read_text()).sign_sha256(b"header.payload") == sig
    jwt = rsa.jwt_rs256(rsa.load_pem(key.read_text()), {"iss": "1"})
    assert json.loads(base64.urlsafe_b64decode(jwt.split(".")[0] + "==")) == {"alg": "RS256", "typ": "JWT"}
    with pytest.raises(rsa.KeyError_):
        rsa.load_pem("-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END ENCRYPTED PRIVATE KEY-----")


def test_selftest_golden_agrees():
    golden = json.load(open("goldens/selftest.json"))
    assert selftest.digest() == selftest.EXPECTED == golden["expected"]["digest"] == golden["key_inputs"]["selftest"]


def test_setup_manifest_flow(tmp_path):
    """The local page posts a manifest with the narrow permissions, the callback checks state, the key file is 0600."""
    import threading
    import urllib.request
    from oarbank_ci import setup

    flow = setup._Flow("CI test", "https://github.com", "acme")
    srv = setup.http.server.HTTPServer(("127.0.0.1", 0), setup._handler(flow, "https://example.com"))
    port = srv.server_address[1]
    flow.redirect = f"http://127.0.0.1:{port}/callback"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "https://github.com/organizations/acme/settings/apps/new?state=" + flow.state in page
        assert "&quot;checks&quot;: &quot;write&quot;" in page and "&quot;active&quot;: false" in page
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=x&state=wrong")
        except urllib.error.HTTPError as e:
            assert e.code == 400
        assert not flow.done.is_set()
        urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=abc&state={flow.state}")
        assert flow.done.is_set() and flow.code == "abc"
    finally:
        srv.shutdown()
    key = setup.save_key({"slug": "ci-test", "pem": "-----BEGIN-----"}, tmp_path / "k")
    assert key.stat().st_mode & 0o777 == 0o600
    steps = setup.next_steps({"name": "CI test", "id": 9, "html_url": "https://github.com/apps/ci-test"}, key)
    assert "oarbank settings set github_app_id 9 --module ci" in steps
    assert "https://github.com/apps/ci-test/installations/new" in steps
    assert setup.api_base("https://ghe.example.com") == "https://ghe.example.com/api/v3"


def test_xcode_check(tmp_path):
    import os
    import subprocess
    from oarbank_ci.executors import XCODE_CHECK
    fake = tmp_path / "xcodebuild"
    fake.write_text("#!/bin/sh\necho 'Xcode 27.2.1'\necho 'Build version 27C1'\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}

    def run(want):
        return subprocess.run(["bash", "-c", XCODE_CHECK + "\necho passed"], env={**env, "OARBANK_CI_XCODE": want},
                              capture_output=True, text=True)

    for ok in ("27.2", "27", ">=27, <28", ">=27.2.1", "<=27.2"):
        r = run(ok)
        assert r.returncode == 0 and "passed" in r.stdout, (ok, r.stdout, r.stderr)
    for bad in ("27.3", "26", ">=28", "<27.2"):
        r = run(bad)
        assert r.returncode == 2 and "the job asks for" in r.stdout, (bad, r.stdout, r.stderr)


def test_vm_run_script_with_fake_lume(tmp_path):
    """The vm lane's script: sweeps stopped leftovers, clones, waits for SSH, runs the job, always deletes its clone."""
    import os
    import subprocess
    from oarbank_ci.executors import VM_RUN
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    calls = tmp_path / "calls"
    fakes = {
        "lume": f"""#!/bin/bash
echo "lume $*" >> {calls}
case "$1" in
  ls) echo '[{{"name":"oarci-old","status":"stopped"}},{{"name":"oarci-live","status":"running"}},{{"name":"golden","status":"stopped"}}]';;
  get) echo '{{"name":"x","ipAddress":"192.0.2.10"}}';;
esac
exit 0
""",
        "nc": "#!/bin/sh\nexit 0\n",
        "rsync": f"#!/bin/sh\necho \"rsync $*\" >> {calls}\n",
        "ssh": f"#!/bin/bash\necho \"ssh ${{@: -2:1}} key=$(cat \"$2\")\" >> {calls}\nbash -s\n",
    }
    for name, body in fakes.items():
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    job = tmp_path / "job.sh"
    job.write_text("echo running in vm; exit 3\n")
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "OARBANK_CI_JOB_ID": "j1", "OARBANK_CI_VM_IMAGE": "golden",
           "OARBANK_CI_VM_USER": "admin", "OARBANK_CI_VM_SCRIPT": str(job),
           "OARBANK_CI_SRC": str(tmp_path)}
    r = subprocess.run(["/bin/bash", "-c", VM_RUN], env=env, input="KEY\n", capture_output=True, text=True, timeout=60)
    log = calls.read_text()
    assert r.returncode == 3 and "running in vm" in r.stdout, (r.stdout, r.stderr)
    assert "lume delete oarci-old --force" in log            # stopped leftover swept
    assert "lume delete oarci-live" not in log and "lume delete golden" not in log
    assert "lume clone golden oarci-j1" in log and "ssh admin@192.0.2.10 key=KEY" in log
    assert log.rstrip().splitlines()[-1] == "lume delete oarci-j1 --force"


def test_quiet_jobs_go_to_run_to_completion_stages():
    from oarbank_ci import planner
    head = {"repo": "o/a", "sha": "a" * 40, "ref": "main", "pr": None, "event": "push", "private": True,
            "installation": 1, "checks": {}, "nonce": "", "head_repo": "o/a",
            "jobs": [["t", "linux", 600, 1, 0, 0], ["m", "macos", 600, 1, 0, 0], ["n", "linux", 600, 0, 0, 0]]}
    effects = planner.plan_head("h" * 32, head, {})
    jobs = {j["spec"]["job"]: j for e in effects if e.kind == "jobs.enqueue" for j in e.args["jobs"]}
    assert jobs["t"]["stage"] == "linux_quiet" and jobs["m"]["stage"] == "macos_quiet" and jobs["n"]["stage"] == "linux"
    assert jobs["t"]["timeout_s"] <= 1800 and jobs["t"]["resources"]["cpu"] == 12



def test_jobs_keep_their_stage_pools():
    """A job's resources replace its stage's on Oarbank core before 2.13.2: never drop the stage's pool."""
    from oarbank_ci import planner
    head = {"repo": "o/a", "sha": "a" * 40, "ref": "main", "pr": None, "event": "push", "private": True,
            "installation": 1, "checks": {}, "nonce": "", "head_repo": "o/a", "source": "lib",
            "jobs": [["l", "linux", 600, 0, 2, 3], ["m", "macos", 600, 0, 6, 10], ["v", "vm", 600, 0, 0, 0]]}
    jobs = {j["spec"]["job"]: j for e in planner.plan_head("h" * 32, head, {}) if e.kind == "jobs.enqueue"
            for j in e.args["jobs"]}
    assert jobs["l"]["resources"] == {"cpu": 2.0, "mem_gb": 3.0, "pools": {"containers": 1}}
    assert "resources" not in jobs["m"] and "resources" not in jobs["v"]      # the stage's size and account pool
    resolve = [j for e in planner.resolve_job("lib", "n1", {}, "git_resolve_mac") if e.kind == "jobs.enqueue"
               for j in e.args["jobs"]]
    assert resolve and "resources" not in resolve[0]

def test_quiet_config_limits():
    import pytest
    from oarbank_ci import config
    base = 'version = 1\n[[job]]\nname = "q"\nrun = "x"\nquiet = true\n'
    config.parse(base + 'lane = "linux"\ntimeout = "20m"\n')
    with pytest.raises(config.ConfigError, match="quiet job runs at most 25"):
        config.parse(base + 'lane = "linux"\ntimeout = "40m"\n')
    with pytest.raises(config.ConfigError, match="quiet: only for lanes"):
        config.parse(base + 'lane = "vm"\ntimeout = "5m"\n')


def test_host_session_executor_against_a_fake_broker(tmp_path, monkeypatch):
    """The macos executor: shares the caches once, runs bash in the work dir with the job's env and stdin, maps
    timeouts and node refusals (requeue) the way the runner expects."""
    import pytest
    from oarbank_sdk import broker
    from oarbank_ci import executors

    calls = []

    def fake_run(argv, cwd=".", env=None, timeout_s=3600, stdin=None, share=None, on_output=None):
        calls.append({"argv": argv, "cwd": cwd, "env": env, "stdin": stdin, "share": share})
        if env.get("MODE") == "refuse":
            raise broker.BrokerError("host_session_unavailable", "busy")
        return broker.SessionResult(exit_code=None if env.get("MODE") == "slow" else 3,
                                    timed_out=env.get("MODE") == "slow",
                                    shared={"data:cache": "/d/cache", "data:mirrors": "/d/mirrors"})

    monkeypatch.setattr(broker, "available", lambda: True)
    monkeypatch.setattr(broker, "status", lambda timeout_s=30: {"host_session": {"available": True, "pool": "oarbank-ci"}})
    monkeypatch.setattr(broker, "host_session_run", fake_run)
    ex = executors.HostSessionExecutor(tmp_path, tmp_path / "data")
    (tmp_path / "logs").mkdir()
    r = ex.run("echo hi", {"MODE": "ok"}, tmp_path / "logs" / "job.log", 60, stdin="k")
    assert r.exit_code == 3
    first, job = calls[0], calls[1]
    assert first["argv"] == ["/usr/bin/true"] and first["share"] == ["data:cache", "data:mirrors"]
    assert job["cwd"] == "." and job["stdin"] == "k" and job["env"]["OARBANK_CI_CACHE"] == "/d/cache"
    assert "exec >>logs/job.log" in job["argv"][2] and 'OARBANK_CI_SRC="$PWD/src"' in job["argv"][2]
    assert 'TMPDIR="$PWD/tmp/"' in job["argv"][2] and 'mkdir -p "$TMPDIR"' in job["argv"][2]
    assert ex.run("x", {"MODE": "slow"}, tmp_path / "logs" / "job.log", 1).exit_code is None
    assert len([c for c in calls if c["argv"] == ["/usr/bin/true"]]) == 1          # shared once
    with pytest.raises(executors.InfraError, match="no free host-session slot"):
        ex.run("x", {"MODE": "refuse"}, tmp_path / "logs" / "job.log", 1)
    monkeypatch.setattr(broker, "status", lambda timeout_s=30: {"host_session": {"available": False, "reason": "not assigned"}})
    with pytest.raises(executors.InfraError, match="not assigned"):
        executors.HostSessionExecutor(tmp_path, tmp_path / "data")


def test_runner_settings_reach_nodes():
    """Oarbank delivers only node-scoped module settings to runners and workloads: every key they read must be one."""
    import json
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    schema = json.loads((root / "schemas" / "settings.schema.json").read_text())["properties"]
    read = set()
    for f in ("runner.py", "watcher.py"):      # runners and the watcher workload both get the node's settings file
        read |= set(re.findall(r'(?:settings|doc)\.get\("([a-z_]+)"', (root / "oarbank_ci" / f).read_text()))
    read &= set(schema)
    assert read, "the runner reads no settings?"
    fleet_only = sorted(k for k in read if (schema[k].get("x-oarbank") or {}).get("scope", "fleet") != "node")
    assert not fleet_only, f"runner reads fleet-scoped settings it will never get: {fleet_only}"


def test_rust_on_macos_without_a_toolchain_file_uses_stable(tmp_path):
    """The shared rustup home has no default toolchain: it gets stable once; toolchain files still win."""
    import subprocess
    from oarbank_ci import profiles
    cache, src, bin_ = tmp_path / "cache", tmp_path / "src", tmp_path / "cache" / "cargo" / "bin"
    bin_.mkdir(parents=True)
    src.mkdir()
    log, state = tmp_path / "calls", tmp_path / "default"
    (bin_ / "rustup").write_text(
        "#!/bin/sh\n"
        f'echo "$* [${{RUSTUP_TOOLCHAIN:-}}]" >> {log}\n'
        f'if [ "$1" = default ] && [ -z "$2" ]; then [ -f {state} ] && cat {state} && exit 0; exit 1; fi\n'
        f'if [ "$1" = default ]; then echo "$2" > {state}; fi\n')
    (bin_ / "rustup").chmod(0o755)
    setup = profiles.resolve(["rust"])["host_setup"]
    script = "set -eo pipefail\n" + "\n".join(setup) + '\necho "tc=${RUSTUP_TOOLCHAIN:-}"\n'
    env = {"PATH": "/usr/bin:/bin", "OARBANK_CI_CACHE": str(cache)}
    r = subprocess.run(["/bin/bash", "-c", script], cwd=src, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert state.read_text().strip() == "stable" and "tc=\n" in r.stdout      # no override: toolchain files win
    calls = log.read_text()
    r = subprocess.run(["/bin/bash", "-c", script], cwd=src, capture_output=True, text=True, env=env)
    assert r.returncode == 0 and log.read_text().count("default stable") == calls.count("default stable")
