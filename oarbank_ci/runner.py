"""The node side (runner protocol 1): stages `linux`, `macos` and `vm` run one CI job; `selftest` certifies the node.

One CI job:
1. Mint two short-lived GitHub tokens: checks write on this repository, and contents read for the checkout.
2. Mark the check run in progress (or create it, for runs started from the console).
3. Check the commit out through the lane's executor, with the read token only.
4. Run the profiles' setup and the job's command through the executor, with no token at all.
5. While it runs, put the log's tail on the check run every 30 s; at the end, the conclusion, a summary,
   annotations and the full log's location.

A build that fails is a CI result like any other: the runner writes `result.json` with conclusion "failure" and exits 0.
Only a node problem (no container runtime, checkout impossible, the broker refusing) is an Oarbank failure: exit 75
(transient), so Oarbank runs the job on another node.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import socket
import sys
import threading
import time
from pathlib import Path

from . import VERSION, config, gitsource, github, janitor, logs, profiles, retries, selftest
from .executors import (SIMULATOR_SETUP, VM_RUN, XCODE_CHECK, ContainerExecutor, HostSessionExecutor, InfraError,
                        LocalExecutor, NotGranted, job_script, tidy)

EXIT_OK, EXIT_JOB, EXIT_HOST, EXIT_TRANSIENT = 0, 2, 3, 75
TAIL_EVERY_S = 30
ALIVE_EVERY_S = 15
LOG_TAIL_MAX = 16000


class HeldClock:
    """Time this job spent frozen. Host protection pauses a job by stopping all of its processes, this runner's too,
    so a tick that comes late by more than `gap_s` is time the job was held, which the result then reports."""

    def __init__(self, tick_s: float = 1.0, gap_s: float = 5.0):
        self.tick_s, self.gap_s, self.held_s, self.holds = tick_s, gap_s, 0.0, 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "HeldClock":
        self._t.start()
        return self

    def stop(self) -> float:
        self._stop.set()
        self._t.join(timeout=2)
        return self.held_s

    def _run(self):
        last = time.monotonic()
        while not self._stop.wait(self.tick_s):
            now = time.monotonic()
            late = now - last - self.tick_s
            if late > self.gap_s:
                self.held_s += late
                self.holds += 1
            last = now


def atomic_write(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


def fail(workdir: Path, reason: str, detail: str, fault: str, retryable: bool) -> int:
    atomic_write(workdir / "failure.json", {"reason": reason, "detail": detail[:2000], "fault": fault,
                                            "retryable": retryable})
    return {"job": EXIT_JOB, "host": EXIT_HOST}.get(fault, EXIT_TRANSIENT)


def result(out: Path, payload: dict):
    atomic_write(out, {"envelope": 1, "schema": "ci/result@1", "module_version": VERSION, "protocol": 1,
                       "effective": {}, "payload": payload})


def _json_env(name: str) -> dict:
    p = os.environ.get(name)
    if not p:
        return {}
    try:
        return dict(json.loads(Path(p).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _tool_path(tool_id: str) -> str | None:
    doc = _json_env("OARBANK_TOOLS_FILE")
    entry = doc.get(tool_id) or (doc.get("tools") or {}).get(tool_id)
    if isinstance(entry, list):
        entry = entry[0] if entry else None
    if isinstance(entry, dict):
        return entry.get("path")
    return entry if isinstance(entry, str) else None


class Reporter:
    """The job's check run on GitHub: in progress, a live log tail, the final conclusion."""

    def __init__(self, http: github.Http, repo: str, sha: str, name: str, check_run_id: int | None,
                 redact: logs.Redactor, details_url: str = ""):
        self.http, self.repo, self.sha, self.name = http, repo, sha, name
        self.id, self.redact, self.details_url = check_run_id, redact, details_url
        self.lock = threading.Lock()

    def start(self, title: str, summary: str):
        fields = {"status": "in_progress", "started_at": _iso(), "output": {"title": title, "summary": summary}}
        if self.details_url:
            fields["details_url"] = self.details_url
        if self.id:
            github.update_check_run(self.http, self.repo, self.id, **fields)
        else:
            run = github.create_check_run(self.http, self.repo, name=self.name, head_sha=self.sha,
                                          external_id=f"{self.sha[:12]}:{self.name}", **fields)
            self.id = int(run["id"])

    def progress(self, title: str, summary: str, text: str):
        try:
            with self.lock:
                github.update_check_run(self.http, self.repo, self.id, output={
                    "title": title, "summary": self.redact(summary), "text": self.redact(text)[:logs.SUMMARY_MAX]})
        except github.GitHubError:
            pass                                  # a missed tail update is harmless

    def finish(self, conclusion: str, title: str, summary: str, text: str, annotations: list[dict]):
        output = {"title": title[:255], "summary": self.redact(summary)[:logs.SUMMARY_MAX],
                  "text": self.redact(text)[:logs.SUMMARY_MAX]}
        first, rest = annotations[:logs.ANNOTATIONS_MAX], annotations[logs.ANNOTATIONS_MAX:]
        if first:
            output["annotations"] = first
        with self.lock:
            github.update_check_run(self.http, self.repo, self.id, status="completed", conclusion=conclusion,
                                    completed_at=_iso(), output=output)
            while rest:
                chunk, rest = rest[:logs.ANNOTATIONS_MAX], rest[logs.ANNOTATIONS_MAX:]
                github.update_check_run(self.http, self.repo, self.id, output={**output, "annotations": chunk})

    def requeue(self, why: str):
        try:
            github.update_check_run(self.http, self.repo, self.id, status="queued",
                                    output={"title": "Queued again", "summary": f"The node could not run it: {why}. "
                                            "Oarbank runs it on another node."})
        except github.GitHubError:
            pass


class NullReporter:
    """A git source's job: nothing to report to; the result and the log's tail go to Oarbank."""

    def start(self, title: str, summary: str):
        pass

    def progress(self, title: str, summary: str, text: str):
        pass

    def finish(self, conclusion: str, title: str, summary: str, text: str, annotations: list[dict]):
        pass

    def requeue(self, why: str):
        pass


def _iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Every executor a job made: run() cleans each up when the job ends, however it ends (see janitor.py for the rest).
_EXECUTORS: list = []


def _data_dir(workdir: Path) -> Path:
    if os.environ.get("OARBANK_CI_LOCAL") == "1":
        return workdir / "cache"
    return Path(os.environ.get("OARBANK_MODULE_DATA") or workdir / "data")


def _executor(lane: str, workdir: Path, image_ref: str | None, caches: list, cpus, mem_gb):
    if os.environ.get("OARBANK_CI_LOCAL") == "1":
        ex = LocalExecutor(workdir, workdir / "cache")
    elif lane == "linux":
        if not image_ref:
            raise InfraError("ci/no_image", "the job names no image (pick a profile or set image)")
        ex = ContainerExecutor(image_ref, caches, cpus, mem_gb)
    else:
        ex = HostSessionExecutor(workdir, _data_dir(workdir))
    _EXECUTORS.append(ex)
    return ex


def _clean_up(workdir: Path):
    """The end of every job, on every path out of it: each executor's own cleanup, then the work directory (all of it
    but logs/, result.json and the runner's own files)."""
    while _EXECUTORS:
        ex = _EXECUTORS.pop()
        try:
            ex.cleanup()
        except Exception:                                    # noqa: BLE001 (cleanup never changes the job's result)
            pass
    tidy(workdir)


def _node_name(settings: dict) -> str:
    """The name to show for this node. A job isn't told the node's name in Oarbank, so a setting can give it."""
    return str(settings.get("node_name") or "").strip() or socket.gethostname().split(".")[0]


def run_job(spec: dict, workdir: Path, out: Path) -> int:
    p = spec.get("payload") or {}
    repo, sha, job_name, lane = p.get("repo"), p.get("sha"), p.get("job"), p.get("lane")
    if not (repo and sha and job_name and lane):
        return fail(workdir, "ci/bad_spec", "the spec lacks repo, sha, job or lane", "job", False)
    secrets = _json_env("OARBANK_SECRETS_FILE")
    settings = _json_env("OARBANK_SETTINGS_FILE")
    node = _node_name(settings)
    # GitHub shows a public repository's checks to anyone, so they never name the machine
    shown = node if p.get("private") is True else ""
    on_title, on_text = (f" on {shown}", f"On `{shown}`") if shown else ("", "On a node")
    source = p.get("source")
    if source:
        # A git source: no GitHub at all. Credentials from the secret git_credentials; results stay in Oarbank.
        src = gitsource.find(settings.get("git_sources"), source)
        if not src:
            return fail(workdir, "ci/unknown_source", f"no git source named {source!r} in the setting git_sources",
                        "job", False)
        creds = gitsource.credentials(secrets.get("git_credentials"))
        redact = logs.Redactor(gitsource.redactions(creds))
        rep = NullReporter()
        checkout_env = {**gitsource.git_env(src, creds, settings.get("git_known_hosts") or ""), "OARBANK_CI_SHA": sha,
                        "OARBANK_CI_SUBMODULES": "1"}
        read_http = None
    else:
        key, app_id = secrets.get("github_app_key"), settings.get("github_app_id")
        if not key or not app_id:
            return fail(workdir, "ci/not_configured", "github_app_key or github_app_id is not set", "host", True)
        app = github.App(app_id, key, settings.get("github_api") or github.API)
        iid = int(p.get("installation") or 0) or app.installation_for(*repo.split("/", 1))
        owner, name = repo.split("/", 1)
        checks_token = app.token(iid, repositories=[name], permissions={"checks": "write", "metadata": "read"})
        read_token = app.token(iid, permissions={"contents": "read", "metadata": "read"})
        redact = logs.Redactor([checks_token, read_token, key])
        http = github.Http(checks_token, settings.get("github_api") or github.API)
        rep = Reporter(http, repo, sha, job_name, p.get("check_run_id"), redact, settings.get("console_url") or "")
        checkout_env = {"OARBANK_CI_REPO": repo, "OARBANK_CI_SHA": sha, "OARBANK_CI_GIT_TOKEN": read_token,
                        "OARBANK_CI_SUBMODULES": "1",
                        "OARBANK_CI_GIT_BASE": settings.get("github_git") or "https://github.com"}
        read_http = github.Http(read_token, http.api)
    rep.start(f"Running{on_title}", f"{on_text} ({lane} lane). Checking out {sha[:7]}…")

    (workdir / "logs").mkdir(exist_ok=True)
    (workdir / "src").mkdir(exist_ok=True)
    log = workdir / "logs" / "job.log"
    log.touch()
    started = time.time()
    held = HeldClock().start()

    def requeue_or_give_up(e: InfraError) -> int:
        """Another try, unless this node has tried too often: Oarbank puts no limit on transient ends."""
        why = retries.give_up(_data_dir(workdir), p, e.code)
        if not why:
            rep.requeue(e.detail[:200])
            return fail(workdir, e.code, e.detail, "transient", True)
        detail = f"{why}. The last problem ({e.code}):\n\n{e.detail}"
        rep.finish("failure", "The node could not run it", f"`{job_name}`: {detail}", "", [])
        result(out, {"conclusion": "failure", "seconds": time.time() - started, "node": node, "exit_code": None,
                     **({"log_tail": detail[:logs.SUMMARY_MAX]} if source else {})})
        return EXIT_OK

    def not_allowed(e: NotGranted) -> int:
        rep.finish("failure", "Not allowed here", f"`{job_name}`: {e.detail}", "", [])
        result(out, {"conclusion": "failure", "seconds": time.time() - started, "node": node, "exit_code": None,
                     **({"log_tail": f"Not allowed here: {e.detail}"[:logs.SUMMARY_MAX]} if source else {})})
        return EXIT_OK

    # The job's own definition comes from the commit itself, after checkout (the spec only names it).
    try:
        prof_custom = settings.get("profiles") or {}
        images = settings.get("images") or {}
        image_ref = None
        if lane == "linux" and read_http is not None:
            # GitHub: the image must be known before checkout; read the config through the API
            text = github.read_file(read_http, repo, config.PATH, sha) or ""
            cfg = config.parse(text)
            job = next(j for j in cfg.jobs if j.name == job_name)
            prof = profiles.resolve(list(cfg.profiles) + list(job.profiles), prof_custom)
            image_ref = _image(images, job.image or prof["image"] or "base")
        elif lane == "linux":
            image_ref = _image(images, "base")       # a git source: check out with the base image, then pick
        ex = _executor(lane, workdir, image_ref, [], None, None)
        co = ex.checkout(checkout_env, log, 900)
        if co.exit_code != 0:
            # 75: the git server could not be reached. Anything else is not the network, and rarely goes away.
            raise InfraError("ci/fetch_failed" if co.exit_code == 75 else "ci/checkout_failed", logs.tail(redact(log.read_text(errors="replace")), 20))
        cfg_path = workdir / "src" / config.PATH
        if cfg_path.exists():
            cfg = config.parse(cfg_path.read_text(encoding="utf-8"))
        elif lane != "linux" or read_http is None:
            raise ValueError(f"the checkout has no {config.PATH}")
        job = next(j for j in cfg.jobs if j.name == job_name)
        prof = profiles.resolve(list(cfg.profiles) + list(job.profiles), prof_custom)
        if lane == "linux" and read_http is None:
            want = _image(images, job.image or prof["image"] or "base")
            if want != image_ref:
                ex = _executor(lane, workdir, want, [], None, None)
        if lane == "linux" and prof["caches"]:
            ex.caches = prof["caches"]
    except NotGranted as e:
        return not_allowed(e)
    except InfraError as e:
        return requeue_or_give_up(e)
    except (config.ConfigError, ValueError, StopIteration) as e:
        rep.finish("failure", "Configuration problem", f"`{job_name}`: {e}", "", [])
        result(out, {"conclusion": "failure", "seconds": time.time() - started, "node": node, "exit_code": None,
                     **({"log_tail": f"Configuration problem: {e}"[:logs.SUMMARY_MAX]} if source else {})})
        return EXIT_OK

    env = {**dict(cfg.env), **prof["env"], **dict(job.env), "OARBANK_CI_REPO": repo, "OARBANK_CI_SHA": sha,
           "OARBANK_CI_REF": p.get("ref") or "", "OARBANK_CI_EVENT": p.get("event") or "",
           "OARBANK_CI_PR": str(p.get("pr") or ""), "OARBANK_CI_JOB": job_name,
           "OARBANK_CI_JOB_ID": os.environ.get("OARBANK_ATTEMPT_ID", str(int(started)))[-12:]}
    setup = list(prof["setup"] if lane == "linux" else prof["host_setup"])
    guest_setup: list[str] = []
    if lane == "macos":
        dev = _tool_path("xcode")
        if dev:
            env["DEVELOPER_DIR"] = str(Path(dev).parent.parent) if dev.endswith("xcodebuild") else dev
        if job.simulator:
            env["OARBANK_CI_SIMULATOR_TYPE"] = job.simulator
            (guest_setup if job.guest_run else setup).insert(0, SIMULATOR_SETUP)    # where the tests are
        if job.xcode:
            env["OARBANK_CI_XCODE"] = job.xcode
            setup.insert(0, XCODE_CHECK)
            guest_setup.insert(0, XCODE_CHECK)                  # the guest's image has an Xcode of its own
    script = job_script(setup, job.run)
    stdin = None
    if lane == "vm":
        script_path = workdir / "job.sh"
        script_path.write_text(script, encoding="utf-8")
        stdin = secrets.get("vm_ssh_key") or ""             # the script keeps it in a private temp file
        env.update({"OARBANK_CI_VM_IMAGE": settings.get("vm_image") or "oarbank-ci-macos",
                    "OARBANK_CI_VM_USER": settings.get("vm_user") or "admin",
                    "OARBANK_CI_VM_SCRIPT": os.path.relpath(script_path, workdir)})
        script = VM_RUN

    stop = threading.Event()

    def tail_loop():
        last = ""
        while not stop.wait(TAIL_EVERY_S):
            text = log.read_text(errors="replace") if log.exists() else ""
            t = logs.tail(text)
            if t != last:
                rep.progress(f"Running{on_title}", f"{on_text} for {int(time.time() - started)} s", "```\n" + t + "\n```")
                last = t

    threading.Thread(target=tail_loop, daemon=True).start()
    try:
        r = ex.run(script, env, log, job.timeout_s, stdin=stdin)
        if job.guest_run and r.exit_code == 0:
            left = max(1.0, job.timeout_s - r.seconds)           # one timeout for both halves
            r = ex.run_guest(job_script(guest_setup, job.guest_run), env, log, left)
    except NotGranted as e:
        stop.set()
        return not_allowed(e)
    except InfraError as e:
        stop.set()
        return requeue_or_give_up(e)
    finally:
        stop.set()
        ex.cleanup()

    retries.forget(_data_dir(workdir), p)
    text = redact(log.read_text(errors="replace"))
    seconds, held_s = time.time() - started, held.stop()
    if r.exit_code is None:
        conclusion, title = "timed_out", f"Timed out after {_dur(job.timeout_s)}{on_title}"
    elif r.exit_code == 0:
        conclusion, title = "success", f"Passed in {_dur(seconds)}{on_title}"
    else:
        conclusion, title = "failure", f"Failed (exit {r.exit_code}) after {_dur(seconds)}{on_title}"
    if held_s >= 1:
        # the time counts against the job's timeout, so say how much of it the host held the job
        title += f" (paused {_dur(held_s)} by host protection, {held.holds}x)"
    roots = [str(workdir / "src"), "/w/src", "/Users/admin/src"]
    ann = logs.annotations(text, roots)
    summary = (f"**{title}** ({lane} lane, {platform.machine()}).\n\n"
               f"Last lines of the log:\n\n```\n{logs.tail(text, 60, 20000)}\n```")
    rep.finish(conclusion, title, summary, "```\n" + logs.tail(text, 400) + "\n```", ann)
    atomic_write(workdir / "log-index.json", {"lines": text.count("\n"), "bytes": len(text)})
    payload = {"conclusion": conclusion, "seconds": round(seconds, 1), "node": node, "exit_code": r.exit_code,
               "annotations": len(ann)}
    if held_s >= 1:
        payload["held_s"], payload["holds"] = round(held_s, 1), held.holds
    if source:
        payload["log_tail"] = logs.tail(text, 200, LOG_TAIL_MAX)       # nowhere else to read it: keep it in Oarbank
    result(out, payload)
    return EXIT_OK


def _image(images: dict, name: str) -> str:
    ref = images.get(name)
    if not ref:
        raise ValueError(f"image {name!r} is not in the module's images setting")
    return ref


# ---- resolve: which commits of a git source to build -----------------------------------------------------------------

def run_resolve(spec: dict, workdir: Path, out: Path) -> int:
    """List the source's branches, read `.oarbank/ci.toml` at each changed one and report the jobs to run. Always
    writes a result (with `error` when the server can't be read), so the coordinator can show what went wrong; only a
    node problem (no container runtime, no host session) is an Oarbank failure."""
    p = spec.get("payload") or {}
    name = str(p.get("source") or "")
    settings = _json_env("OARBANK_SETTINGS_FILE")
    secrets = _json_env("OARBANK_SECRETS_FILE")
    node = _node_name(settings)
    started = time.time()

    def done(**extra) -> int:
        result(out, {"resolve": True, "source": name, "node": node, "seconds": round(time.time() - started, 1),
                     "conclusion": "failure" if extra.get("error") else "success", **extra})
        return EXIT_OK

    src = gitsource.find(settings.get("git_sources"), name)
    if not src:
        return done(error=f"no git source named {name!r} in the setting git_sources")
    creds = gitsource.credentials(secrets.get("git_credentials"))
    redact = logs.Redactor(gitsource.redactions(creds))
    env = gitsource.git_env(src, creds, settings.get("git_known_hosts") or "")
    lane = "macos" if spec.get("stage") == "git_resolve_mac" else "linux"
    (workdir / "logs").mkdir(exist_ok=True)
    (workdir / "src").mkdir(exist_ok=True)
    log = workdir / "logs" / "job.log"
    log.touch()
    ex = None
    try:
        local = os.environ.get("OARBANK_CI_LOCAL") == "1"
        image_ref = _image(settings.get("images") or {}, "base") if lane == "linux" and not local else None
        ex = _executor(lane, workdir, image_ref, [], 1, 1)
        r = ex.run(gitsource.LS_SCRIPT, env, log, 300)
        text = log.read_text(errors="replace")
        if r.exit_code != 0:
            return done(error="cannot list the branches: " + logs.tail(redact(text), 8, 1500))
        default, heads = gitsource.parse_ls(text)
        known = {str(k): str(v) for k, v in (p.get("known") or {}).items()}
        want_ref = str(p.get("want_ref") or "")
        if p.get("manual") and not want_ref:
            want_ref = default
        patterns = list(src.branches) or list(p.get("patterns") or [])
        if not default and not patterns and not want_ref:
            return done(error="the server does not name its default branch: set branches for this source")
        fetch, matched = gitsource.plan_fetch(default, heads, patterns, known, want_ref)
        if want_ref and not fetch:
            return done(error=f"the remote has no branch {want_ref!r}")
        cfgs = {}
        if fetch:
            log.write_text("")
            r = ex.run(gitsource.FETCH_SCRIPT, {**env, "OARBANK_CI_FETCH": "\n".join(fetch)}, log, 600)
            text = log.read_text(errors="replace")
            if r.exit_code != 0:
                return done(error="cannot read the branches: " + logs.tail(redact(text), 8, 1500))
            cfgs = gitsource.parse_cfg(text)
    except NotGranted as e:
        return done(error=e.detail)
    except InfraError as e:
        return fail(workdir, e.code, e.detail, "transient", True)
    except ValueError as e:
        return done(error=str(e))
    finally:
        if ex is not None:
            ex.cleanup()

    event = "manual" if p.get("manual") else "push"
    only = set(p.get("jobs") or [])
    out_heads, new_known, extra = [], dict(known), {}
    for b in fetch:
        sha, text = cfgs.get(b, ("!", None))
        if sha == "!":
            continue                                          # could not fetch it: try again next time
        new_known[b] = sha
        if text is None:
            continue                                          # no .oarbank/ci.toml at this commit
        h = {"ref": b, "sha": sha, "event": event, "jobs": [], "config_error": ""}
        try:
            if len(text.encode()) > gitsource.MAX_CONFIG_BYTES:
                raise config.ConfigError([f"{config.PATH}: larger than 64 KiB"])
            cfg = config.parse(text)
            jobs = [j for j in cfg.jobs_for(event) if not only or j.name in only]
            h["jobs"] = [j.compact() for j in jobs]
            if b == default and not p.get("manual"):
                extra["patterns"] = list(cfg.branches)
                extra["schedules"] = [[j.name, j.schedule, j.lane, j.timeout_s, j.mode]
                                      for j in cfg.jobs if j.schedule][:32]
        except config.ConfigError as e:
            h["config_error"] = "; ".join(e.problems)[:1000]
        if h["jobs"] or h["config_error"]:
            out_heads.append(h)
    if not p.get("manual"):
        # forget branches that are gone or no longer match; keep the ones not read yet as they were
        new_known = {b: new_known[b] for b in matched if b in new_known}
    return done(default_branch=default, branches=new_known, heads=out_heads, **extra)


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _dur(s: float) -> str:
    s = int(s)
    return f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"


@contextlib.contextmanager
def alive():
    """Oarbank ends an attempt that uses no CPU and prints nothing for a minute, and runs it again without limit. A job
    may wait quietly (a slow download, a hung test), and its own timeout is what must end it: so print a dot."""
    stop = threading.Event()

    def beat():
        while not stop.wait(ALIVE_EVERY_S):
            print(".", end="", flush=True)

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(5)


def run(spec_path: Path, workdir: Path, out: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("stage") == "selftest" or (spec.get("payload") or {}).get("selftest"):
        result(out, {"selftest": True, "digest": selftest.digest()})
        return EXIT_OK
    data = _data_dir(workdir)
    try:
        done = janitor.sweep(data, _json_env("OARBANK_SETTINGS_FILE"))
        if done and (done["removed"] or done["failed"]):
            print(f"oarbank-ci: freed {done['freed_gb']} GB of old CI data: {', '.join(done['removed'][:20])}"
                  + (f"; could not remove {', '.join(done['failed'][:10])}" if done["failed"] else ""), file=sys.stderr)
    except Exception as e:                                   # noqa: BLE001 (housekeeping never fails a job)
        print(f"oarbank-ci: the data sweep failed: {e}", file=sys.stderr)
    with janitor.in_use(data), alive():
        try:
            if (spec.get("payload") or {}).get("resolve"):
                return run_resolve(spec, workdir, out)
            try:
                return run_job(spec, workdir, out)
            except github.GitHubError as e:
                return fail(workdir, "ci/github", str(e), "transient", True)
        finally:
            _clean_up(workdir)


def doctor() -> int:
    checks = [{"name": "python", "ok": sys.version_info >= (3, 11), "detail": sys.version.split()[0]}]
    try:
        ok = selftest.digest() == selftest.EXPECTED
        checks.append({"name": "selftest", "ok": ok, "detail": "matches" if ok else "differs from the golden"})
    except Exception as e:                                   # noqa: BLE001
        checks.append({"name": "selftest", "ok": False, "detail": str(e)[:200]})
    capabilities = []
    try:
        from oarbank_sdk import broker
        if broker.available():
            st = broker.status(timeout_s=10)
            capabilities.append("ci.containers")
            if (st.get("host_session") or {}).get("available"):
                capabilities.append("ci.host_session")
    except Exception as e:                                   # noqa: BLE001 (the doctor reports, never crashes)
        checks.append({"name": "broker", "ok": True, "detail": f"not available: {e}"[:200]})
    data = Path(os.environ.get("OARBANK_MODULE_DATA") or ".")
    try:
        st = os.statvfs(data)
        free_gb = st.f_bavail * st.f_frsize / 1e9
        checks.append({"name": "disk", "ok": free_gb >= 30, "detail": f"{free_gb:.0f} GB free (needs 30)"})
    except OSError:
        pass
    js = janitor.status(data)
    if js:
        ago = int((time.time() - float(js.get("at") or 0)) // 60)
        checks.append({"name": "cleanup", "ok": not js.get("failed"),
                       "detail": (f"last sweep {ago} min ago: caches {js.get('cache_gb')} GB, freed {js.get('freed_gb')} GB"
                                  + (f"; could not remove {', '.join(js['failed'][:5])}" if js.get("failed") else ""))[:200]})
    healthy = all(c["ok"] for c in checks)
    print(json.dumps({"runner_protocol": {"supported": [1]}, "health": "healthy" if healthy else "unhealthy",
                      "capabilities": capabilities, "attrs": {"module_version": VERSION}, "checks": checks}))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="oarbank-ci-runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--spec", required=True)
    r.add_argument("--workdir", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--events")
    d = sub.add_parser("doctor")
    d.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "doctor":
        return doctor()
    return run(Path(a.spec), Path(a.workdir), Path(a.out))
