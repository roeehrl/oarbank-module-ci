"""Linux jobs name their container images, and an image a node will never allow fails the job once."""
import json
import tomllib

import pytest

from oarbank_ci import executors, planner

D = "@sha256:" + "a" * 64
OWN = planner.IMAGE_SET + "base" + D
RUST = planner.IMAGE_SET + "rust" + D
SETTINGS = {"images": {"base": OWN, "rust": RUST, "again": OWN, "other": "docker.io/library/alpine" + D,
                       "unpinned": planner.IMAGE_SET + "x:1"}}


def _jobs(effects):
    return [j for e in effects if e.kind == "jobs.enqueue" for j in e.args["jobs"]]


def test_the_image_set_is_the_manifests():
    m = tomllib.load(open("oarbank-module.toml", "rb"))
    assert [f"{s['registry']}/{s['repository']}" for s in m["sandbox"]["container_sets"]] == [planner.IMAGE_SET]


@pytest.mark.parametrize("source", ["", "lib"])
def test_only_container_jobs_list_images(source):
    """0.4.0 and 0.4.1 listed none, so every node refused every linux job."""
    head = {"repo": "o/a", "sha": "a" * 40, "ref": "main", "pr": None, "event": "push", "private": True,
            "installation": 1, "checks": {}, "nonce": "", "head_repo": "o/a", "source": source,
            "jobs": [["l", "linux", 600, 0, 0, 0], ["q", "linux", 600, 1, 0, 0], ["m", "macos", 600, 0, 0, 0],
                     ["g", "macos", 600, 2, 0, 0], ["v", "vm", 600, 0, 0, 0]]}
    got = {j["spec"]["job"]: j.get("images") for j in _jobs(planner.plan_head("h" * 32, head, SETTINGS))}
    assert got == {"l": [OWN, RUST], "q": [OWN, RUST], "m": None, "g": None, "v": None}
    pools = {s["name"]: s["requires"].get("pools", {}) for s in tomllib.load(open("oarbank-module.toml", "rb"))["stages"]
             if "requires" in s}
    for name, p in pools.items():                                # images only where Oarbank accepts them
        assert bool(planner.images_for(name, SETTINGS)) == ("containers" in p), name


def test_the_resolve_job_lists_images():
    from types import SimpleNamespace as NS
    host = NS(store_get=lambda c, k: None, store_query=lambda *a, **k: [])
    src = {"name": "lib", "url": "https://git.example.com/me/lib.git", "poll_s": 60}
    for on, want in (("linux", [OWN, RUST]), ("macos", None)):
        jobs = _jobs(planner.plan_resolves(host, {**SETTINGS, "git_sources": [src], "git_resolve_on": on}, 1e9))
        assert [j.get("images") for j in jobs] == [want]


def test_a_refused_image_is_not_a_node_problem(monkeypatch):
    from types import SimpleNamespace as NS

    class BrokerError(Exception):
        def __init__(self, code, detail):
            self.code, self.detail = code, detail

    def ex(code):
        def run(*a, **k):
            raise BrokerError(code, "why")
        e = object.__new__(executors.ContainerExecutor)
        e.broker = NS(BrokerError=BrokerError, Mount=lambda *a: a, run=run)
        e.image, e.caches, e.cpus, e.mem_gb = OWN, [], None, None
        return e
    with pytest.raises(executors.NotGranted, match="why"):
        ex("image_not_approved").checkout({}, None)
    with pytest.raises(executors.InfraError) as i:
        ex("registry_unavailable").checkout({}, None)
    assert not isinstance(i.value, executors.NotGranted)


def test_a_job_refused_at_checkout_fails_once(tmp_path, monkeypatch, request):
    from test_git import git
    from test_cleanup import _run
    from oarbank_ci import runner
    work, tmp = request.getfixturevalue("remote")

    def refuse(self, *a, **k):
        raise executors.NotGranted("ci/image_not_approved", "this job does not list it")
    monkeypatch.setattr(executors.LocalExecutor, "checkout", refuse)
    wd = _run(tmp, git("rev-parse", "HEAD", cwd=work), "refused")
    r = json.loads((wd / "result.json").read_text())["payload"]
    assert r["conclusion"] == "failure" and "does not list it" in r["log_tail"]
    assert runner.EXIT_OK == 0


from test_git import remote  # noqa: E402,F401  (the fixture)
