"""The coordinator side: turns what the watcher saw on GitHub into Oarbank campaigns and jobs.

Verbs are pure (module-protocol.md): they read the module's store through host callbacks and return effects.

Flow:
    watcher (workload) --report--> workload.report: store `heads/<id>` (state "new")
    control campaign `c_ci` --campaign.tick every few seconds-->
        new head  -> one campaign per commit (`c_<hash>`), one job per CI job, head state "queued"
        superseded head (a newer commit on the same PR or branch) -> campaigns.cancel
        due schedules -> a head of event "schedule"
    commit campaign --campaign.tick--> every job finished -> campaign done, head "done" with the results

Store collections:
    heads      one per (repo, event, ref or PR, commit, nonce): what to run and its check run ids
    refs       one per (repo, PR or branch): the campaign of the newest commit there, for superseding
    schedules  one per (repo, job): the cron expression and when it last fired

A public pull request nobody trusted yet is stored as state "waiting"; `/ci approve` (seen by the watcher) or the
console's Approve (an operation here) turns it into "new".

Git sources (the setting `git_sources`, no GitHub; see gitsource.py) take another way in:
    control tick -> a source is due (poll_s) or has a "Run now" request -> one `resolve` campaign (`c_r_<hash>`) with
        one job on stage git_resolve (a container) or git_resolve_mac (a host session)
    resolve campaign --campaign.tick (with the job's result)--> a head (state "new") per changed branch, the source's
        known branches, its schedules; then the control tick plans those heads like any other, on the git_* stages.
    sources    one per git source: known branches, patterns, last poll, last error, the open resolve campaign
    requests   one per distinct "Run now" (source, branch, jobs): state new -> resolving -> done or failed
"""
from __future__ import annotations

import hashlib
import json

from oarbank_sdk import effects as fx
from oarbank_sdk import keys
from oarbank_sdk import module_protocol as mp

from . import COMPAT, MODULE_ID, cron, gitsource, selftest
from .config import LANES

CONTROL = "c_ci"
PRIORITY = {"pull_request": 30, "manual": 30, "push": 20, "schedule": 10}
LANE_STAGE = {"linux": "linux", "macos": "macos", "vm": "vm"}
# quiet jobs go to run-to-completion stages: admitted only at full speed, never slowed, released and requeued if
# host protection has to act (core 2.12)
QUIET_STAGE = {"linux": "linux_quiet", "macos": "macos_quiet"}
# jobs with a guest_run reserve one of a Mac's two macOS guests as well (core 2.14); no other job does
GUEST_STAGE = {"macos": "macos_guest"}
DEFAULT_RESOURCES = {"linux": (4.0, 6.0), "macos": (4.0, 8.0), "vm": (4.0, 10.0)}
HOST_SESSION_LANES = ("macos", "vm")
KEEP_DAYS = 30
# The manifest's container set: a node runs an image of it only for a job that lists it.
IMAGE_SET = "ghcr.io/roeehrl/oarbank-ci/"
MAX_HEADS_PER_TICK = 50
TERMINAL = {"done", "failed", "quarantined", "cancelled"}
GIT_PREFIX = "git_"               # a git source's jobs run on git_linux, git_macos, ... (no GitHub secret needed)
RESOLVE_STAGE = {"linux": "git_resolve", "macos": "git_resolve_mac"}
RESOLVE_STALE_S = 1800            # a resolve campaign still open after this long no longer blocks the next poll
LOG_KEEP = 16000                   # a job's log_tail result field (the runner sends at most this)
HEAD_LOG_KEEP = 16000              # per job that did not pass, kept on its commit's head doc
HEAD_LOGS_MAX = 100000             # all of them together (a store document holds at most 256 KiB)
MAX_RESOLVES_PER_TICK = 20


def head_id(repo: str, event: str, where: str, sha: str, nonce: str = "") -> str:
    return hashlib.sha256(f"{repo}\0{event}\0{where}\0{sha}\0{nonce}".encode()).hexdigest()[:32]


def campaign_id(hid: str) -> str:
    return "c_" + hid[:30]


def ref_key(repo: str, event: str, where: str) -> str:
    return hashlib.sha256(f"{repo}\0{event}\0{where}".encode()).hexdigest()[:32]


def where_of(doc: dict) -> str:
    return f"pr/{doc['pr']}" if doc.get("pr") else f"branch/{doc.get('ref', '')}"


def _mode(v) -> int:
    """A reported job's mode (config.Job.mode): 0 plain, 1 quiet, 2 with a macOS guest."""
    n = int(v or 0)
    return n if n in (0, 1, 2) else 0


def stage_for(lane: str, mode: int) -> str:
    return {1: QUIET_STAGE, 2: GUEST_STAGE}.get(mode, LANE_STAGE).get(lane, LANE_STAGE[lane])


def job_key_for(head: dict, job: str, stage: str) -> str:
    return keys.job_key(MODULE_ID, COMPAT, {"repo": head["repo"], "sha": head["sha"], "event": head["event"],
                                            "where": where_of(head), "job": job, "nonce": head.get("nonce", "")},
                        stage)


# ---- validation of what the watcher reports ------------------------------------------------------------------------

def _clean_head(data: dict) -> dict | None:
    """A report event of type "head" -> the store document, or None if it is malformed. Reports come from our own
    watcher, but the coordinator still never trusts their shape."""
    try:
        repo, sha, event = str(data["repo"]), str(data["sha"]), str(data["event"])
        if "/" not in repo or len(sha) != 40 or event not in PRIORITY:
            return None
        jobs = []
        for j in data.get("jobs", []):
            name, lane, timeout_s, quiet, cpu, mem = j
            if lane not in LANES:
                return None
            jobs.append([str(name), lane, int(timeout_s), _mode(quiet), float(cpu or 0), float(mem or 0)])
        checks = {str(k): int(v) for k, v in (data.get("checks") or {}).items()}
        return {"repo": repo, "sha": sha, "event": event, "ref": str(data.get("ref", "")),
                "pr": int(data["pr"]) if data.get("pr") else None, "private": bool(data.get("private")),
                "nonce": str(data.get("nonce", ""))[:40], "jobs": jobs, "checks": checks,
                "installation": int(data.get("installation") or 0), "head_repo": str(data.get("head_repo") or repo),
                "config_error": str(data.get("config_error") or "")[:1000],
                "waiting": bool(data.get("waiting"))}
    except (KeyError, TypeError, ValueError):
        return None


def on_report(p: mp.WorkloadReportParams) -> mp.WorkloadReportResult:
    effects, kept, skipped = [], 0, 0
    for e in p.events:
        kind = e.data.get("t")
        if kind == "head":
            doc = _clean_head(e.data)
            if not doc:
                skipped += 1
                continue
            hid = head_id(doc["repo"], doc["event"], where_of(doc), doc["sha"], doc["nonce"])
            state = "waiting" if doc["waiting"] else "new"     # waiting: a public PR nobody approved yet
            effects.append(fx.store_write("heads", hid, {**doc, "state": state, "seen": e.t, "node": p.node}))
            kept += 1
        elif kind == "schedules":
            repo = str(e.data.get("repo", ""))
            for name, expr, lane, timeout_s, quiet in e.data.get("jobs", [])[:32]:
                try:
                    cron.parse(expr)
                except ValueError:
                    skipped += 1
                    continue
                key = hashlib.sha256(f"{repo}\0{name}".encode()).hexdigest()[:32]
                effects.append(fx.store_write("schedules", key, {
                    "repo": repo, "job": str(name), "expr": expr, "lane": lane, "timeout_s": int(timeout_s),
                    "quiet": _mode(quiet), "ref": str(e.data.get("ref", "")), "sha": str(e.data.get("sha", "")),
                    "private": bool(e.data.get("private")), "installation": int(e.data.get("installation") or 0),
                    "at": e.t}))
                kept += 1
        else:
            skipped += 1
    msg = f"{kept} record(s)" + (f", {skipped} skipped" if skipped else "")
    return mp.WorkloadReportResult(effects=effects, message=msg)


# ---- planning ---------------------------------------------------------------------------------------------------------

def resources_for(lane: str, cpu: float, mem: float, quiet: bool, settings: dict) -> dict | None:
    d_cpu, d_mem = DEFAULT_RESOURCES[lane]
    lanes = settings.get("lanes") or {}
    d_cpu = float(lanes.get(lane, {}).get("cpu", d_cpu))
    d_mem = float(lanes.get(lane, {}).get("mem_gb", d_mem))
    cpu, mem = cpu or d_cpu, mem or d_mem
    if quiet:
        # Run-to-completion keeps protection off the job; reserving a whole node's cores also keeps other CI jobs from
        # running beside it, so its timings are its own.
        cpu = max(cpu, float(settings.get("quiet_cpu", 12)))
    if lane in HOST_SESSION_LANES:
        # Oarbank core before 2.13.2 takes an item's resources in place of its stage's, and an item cannot name the
        # module's account pool, so a sized macOS or VM job would run with no host session. Until then these jobs
        # reserve what their stage says (cpu 4, 8 or 10 GB): None asks for exactly that.
        return None
    return {"cpu": cpu, "mem_gb": mem, "pools": {"containers": 1}}     # the stage's pool, kept when sizing


def images_for(stage: str, settings: dict) -> list[str] | None:
    """The images a container job may run: every one in the `images` setting, because which one the job uses is only
    known when the runner reads the commit's ci.toml. References outside the module's own set are left out: Oarbank
    refuses the whole plan for one, while a job that needs it fails alone and says why."""
    if stage.removeprefix(GIT_PREFIX) not in ("linux", "linux_quiet", "resolve"):
        return None
    refs = [r for r in (settings.get("images") or {}).values() if isinstance(r, str) and r.startswith(IMAGE_SET)
            and "@sha256:" in r]
    return list(dict.fromkeys(refs))[:fx.IMAGES_MAX] or None


def plan_head(hid: str, head: dict, settings: dict) -> list[mp.Effect]:
    """Effects for one new head: its campaign, its jobs and the bookkeeping."""
    cid = campaign_id(hid)
    if head.get("config_error"):
        # The watcher already failed the `config` check; nothing to run.
        return [fx.store_write("heads", hid, {**head, "state": "done", "campaign": None, "summary": "config error"})]
    items = []
    source = head.get("source") or ""
    for name, lane, timeout_s, mode, cpu, mem in head["jobs"]:
        stage, quiet = stage_for(lane, mode), mode == 1
        if source:
            stage = GIT_PREFIX + stage
        spec = {"repo": head["repo"], "sha": head["sha"], "ref": head["ref"], "pr": head["pr"], "event": head["event"],
                "job": name, "lane": lane, "private": head["private"], "installation": head["installation"],
                "check_run_id": head["checks"].get(name), "head_repo": head.get("head_repo"),
                "quiet": quiet, "nonce": head.get("nonce", "")}
        if source:
            spec["source"] = source
        items.append(fx.job(job_key_for(head, name, stage), spec, stage=stage,
                            resources=resources_for(lane, cpu, mem, quiet, settings),
                            images=images_for(stage, settings),
                            timeout_s=int(timeout_s) + (300 if quiet else 600),   # room for checkout and teardown
                            priority=PRIORITY[head["event"]], name=f"{head['repo']}@{head['sha'][:7]} {name}"[:120],
                            labels={"repo": head["repo"], "sha": head["sha"], "job": name, "lane": lane}))
    short = head["repo"].split("/")[-1]
    effects = [fx.campaign_create(cid, f"{short}@{head['sha'][:7]} ({where_of(head)})"[:120],
                                  priority=PRIORITY[head["event"]],
                                  labels={"kind": "commit", "repo": head["repo"], "sha": head["sha"], "head": hid})]
    if items:
        effects.append(fx.jobs_enqueue(cid, items))
    effects.append(fx.store_write("heads", hid, {**head, "state": "queued", "campaign": cid}))
    return effects


def supersede(hid: str, head: dict, host) -> list[mp.Effect]:
    """A newer commit on the same PR or branch cancels the older commit's campaign (schedules never supersede)."""
    if head["event"] not in ("pull_request", "push"):
        return []
    rk = ref_key(head["repo"], head["event"], where_of(head))
    prev = host.store_get("refs", rk)
    effects = [fx.store_write("refs", rk, {"repo": head["repo"], "where": where_of(head), "sha": head["sha"],
                                           "campaign": campaign_id(hid), "head": hid})]
    if prev and prev.get("sha") != head["sha"] and prev.get("campaign"):
        old = host.store_get("heads", prev.get("head", ""))
        if old and old.get("state") == "queued":
            effects.append(fx.effect("campaigns.cancel", campaign_id=prev["campaign"]))
            effects.append(fx.store_write("heads", prev["head"], {**old, "state": "superseded",
                                                                   "superseded_by": head["sha"]}))
    return effects


def due_schedules(host, now: float, settings: dict | None = None) -> list[tuple[str, dict, mp.Effect]]:
    out = []
    sources = {s.name for s in gitsource.parse((settings or {}).get("git_sources"))[0]}
    for doc in host.store_query("schedules", limit=500):
        key = doc.get("_key")
        if doc.get("source") and doc["source"] not in sources:
            continue                                  # its git source was removed from the setting
        try:
            fire = cron.due(doc["expr"], doc.get("last_run"), now)
        except (KeyError, ValueError):
            continue
        if fire is None or (doc.get("last_run") and fire <= doc["last_run"]):
            continue
        head = {"repo": doc["repo"], "sha": doc["sha"], "event": "schedule", "ref": doc["ref"], "pr": None,
                "private": doc["private"], "nonce": f"cron-{int(fire)}", "installation": doc["installation"],
                "jobs": [[doc["job"], doc["lane"], doc["timeout_s"], doc["quiet"], 0, 0]], "checks": {},
                "head_repo": doc["repo"], "config_error": ""}
        if doc.get("source"):
            head["source"] = doc["source"]
        hid = head_id(head["repo"], "schedule", where_of(head), head["sha"], head["nonce"])
        rest = {k: v for k, v in doc.items() if k != "_key"}
        out.append((hid, head, fx.store_write("schedules", key, {**rest, "last_run": fire})))
    return out


# ---- git sources ------------------------------------------------------------------------------------------------------

def _plain(doc: dict | None) -> dict:
    return {k: v for k, v in (doc or {}).items() if k != "_key"}


def resolve_job(source: str, nonce: str, payload: dict, stage: str, request: str = "",
                images: list[str] | None = None) -> list[mp.Effect]:
    """One resolve campaign with its one job."""
    cid = "c_r_" + hashlib.sha256(f"{source}\0{nonce}".encode()).hexdigest()[:28]
    key = keys.job_key(MODULE_ID, COMPAT, {"resolve": source, "nonce": nonce}, stage)
    return [fx.campaign_create(cid, f"{source}: look for new commits"[:120], priority=PRIORITY["manual"],
                               labels={"kind": "resolve", "source": source, "request": request}),
            fx.jobs_enqueue(cid, [fx.job(key, payload, stage=stage,       # the stage's size and pool (cpu 1, 0.5 GB)
                                         timeout_s=900, priority=PRIORITY["manual"], name=f"{source} resolve"[:120],
                                         images=images,
                                         labels={"source": source, "resolve": "1"})])]


def expire_requests(host, now: float) -> list[mp.Effect]:
    """Fail Run now requests whose resolve never reported back. A resolve campaign that is cancelled (or lost) is not
    ticked again, so its request would stay "resolving" and every later Run now of it would say it is already queued.
    After RESOLVE_STALE_S (twice the resolve job's timeout) it is failed, and Run now works again. A request from
    before 0.3.3 has no `since`: it gets one now and expires that long after."""
    effects = []
    for r in host.store_query("requests", where={"state": "resolving"}, limit=100):
        rid = r.pop("_key")
        since = r.get("since")
        if since is None:
            effects.append(fx.store_write("requests", rid, {**r, "since": now}))
        elif now - float(since) >= RESOLVE_STALE_S:
            effects.append(fx.store_write("requests", rid, {**r, "state": "failed", "detail": (
                "the resolve job never reported back (cancelled or lost); run it again")}))
    return effects


def plan_resolves(host, settings: dict, now: float) -> list[mp.Effect]:
    """Start a resolve job for each source that is due or has a Run now request, one open per source at a time."""
    sources, _problems = gitsource.parse(settings.get("git_sources"))
    if not sources:
        return []
    stage = RESOLVE_STAGE.get(str(settings.get("git_resolve_on") or "linux"), "git_resolve")
    requests: dict[str, list] = {}
    for r in host.store_query("requests", where={"state": "new"}, limit=100):
        requests.setdefault(r.get("source", ""), []).append(r)
    effects, started = expire_requests(host, now), 0
    for src in sources:
        if started >= MAX_RESOLVES_PER_TICK:
            break
        doc = _plain(host.store_get("sources", src.name)) or {"name": src.name}
        if doc.get("resolving") and now - float(doc.get("resolving_since") or 0) < RESOLVE_STALE_S:
            continue
        base = {"resolve": True, "source": src.name, "known": doc.get("branches") or {},
                "patterns": doc.get("patterns") or []}
        reqs = sorted(requests.get(src.name, []), key=lambda r: r.get("at") or 0)
        if reqs:
            r = reqs[0]
            rid = r.pop("_key")
            nonce = r["nonce"]
            effects += resolve_job(src.name, nonce, {**base, "manual": True, "want_ref": r.get("ref") or "",
                                                     "jobs": r.get("jobs") or [], "nonce": nonce}, stage, rid,
                                   images_for(stage, settings))
            effects.append(fx.store_write("requests", rid, {**r, "state": "resolving", "since": now}))
        elif src.poll_s and now - float(doc.get("last_poll") or 0) >= src.poll_s:
            nonce = f"poll-{int(now)}"
            effects += resolve_job(src.name, nonce, {**base, "nonce": nonce}, stage, images=images_for(stage, settings))
            doc["last_poll"] = now
        else:
            continue
        started += 1
        doc.update({"resolving": True, "resolving_since": now, "url": src.url})
        effects.append(fx.store_write("sources", src.name, doc))
    return effects


def resolve_tick(p: mp.CampaignTickParams, host) -> mp.CampaignTickResult:
    """A resolve campaign: when its job ended, turn its result into heads, known branches and schedules."""
    jobs = p.jobs
    if not jobs or any(j.state not in TERMINAL for j in jobs):
        return mp.CampaignTickResult()
    labels = p.campaign.get("labels") or {}
    name, rid = str(labels.get("source") or ""), str(labels.get("request") or "")
    effects = [fx.campaign_state(p.campaign["campaign_id"], "done")]
    doc = _plain(host.store_get("sources", name)) or {"name": name}
    doc.update({"resolving": False, "resolving_since": None})
    j = jobs[0]
    payload = (j.result.payload if j.result else None) or {}
    req = _plain(host.store_get("requests", rid)) if rid else None
    if j.state != "done" or not payload.get("resolve"):
        why = (j.failure or {}).get("detail") or (j.failure or {}).get("reason") or j.state
        error = f"the resolve job did not finish: {why}"[:500]
    else:
        error = str(payload.get("error") or "")[:500]
    if error:
        doc.update({"last_error": error, "last_error_at": p.now})
        effects.append(fx.store_write("sources", name, doc))
        if req:
            effects.append(fx.store_write("requests", rid, {**req, "state": "failed", "detail": error}))
        return mp.CampaignTickResult(effects=effects, message=error[:200])
    planned = 0
    for h in payload.get("heads") or []:
        try:
            ref, sha, event = str(h["ref"]), str(h["sha"]), str(h["event"])
            jobs_ = [[str(n), lane, int(t), _mode(q), float(c or 0), float(m or 0)]
                     for n, lane, t, q, c, m in h.get("jobs") or [] if lane in LANES]
        except (KeyError, TypeError, ValueError):
            continue
        if len(sha) != 40 or event not in ("push", "manual"):
            continue
        nonce = (req or {}).get("nonce", "") if event == "manual" else ""
        head = {"repo": name, "source": name, "sha": sha, "event": event, "ref": ref, "pr": None, "private": True,
                "nonce": nonce, "jobs": jobs_, "checks": {}, "installation": 0, "head_repo": name,
                "config_error": str(h.get("config_error") or "")[:1000], "waiting": False}
        hid = head_id(name, event, where_of(head), sha, nonce)
        if host.store_get("heads", hid):
            continue
        effects.append(fx.store_write("heads", hid, {**head, "state": "new", "seen": p.now, "node": "",
                                                     **({"requested_by": req.get("actor")} if req else {})}))
        planned += 1
    if isinstance(payload.get("branches"), dict):
        doc["branches"] = {str(k): str(v) for k, v in payload["branches"].items()}
    if "patterns" in payload:
        doc["patterns"] = [str(x) for x in payload.get("patterns") or []][:50]
    if payload.get("default_branch"):
        doc["default_branch"] = str(payload["default_branch"])
    doc.update({"last_ok": p.now, "last_error": ""})
    effects.append(fx.store_write("sources", name, doc))
    if "schedules" in payload:
        keep = set()
        for item in (payload.get("schedules") or [])[:32]:
            try:
                job, expr, lane, timeout_s, quiet = item
                cron.parse(expr)
            except (TypeError, ValueError):
                continue
            if lane not in LANES:
                continue
            key = hashlib.sha256(f"git:{name}\0{job}".encode()).hexdigest()[:32]
            keep.add(key)
            old = _plain(host.store_get("schedules", key))
            effects.append(fx.store_write("schedules", key, {
                **old, "repo": name, "source": name, "job": str(job), "expr": expr, "lane": lane,
                "timeout_s": int(timeout_s), "quiet": _mode(quiet), "ref": doc.get("default_branch", ""),
                "sha": (doc.get("branches") or {}).get(doc.get("default_branch", ""), ""), "private": True,
                "installation": 0, "at": p.now}))
        for old in host.store_query("schedules", where={"source": name}, limit=100):
            if old["_key"] not in keep:
                effects.append(fx.store_delete("schedules", old["_key"]))
    if req:
        effects.append(fx.store_write("requests", rid, {**req, "state": "done",
                                                         "detail": f"{planned} commit(s) to build"}))
    return mp.CampaignTickResult(effects=effects, message=f"{planned} commit(s) found" if planned else "")


def control_tick(p: mp.CampaignTickParams, host, settings: dict) -> mp.CampaignTickResult:
    effects: list[mp.Effect] = []
    planned = 0
    for doc in host.store_query("heads", where={"state": "new"}, limit=MAX_HEADS_PER_TICK):
        hid = doc.pop("_key")
        effects += supersede(hid, doc, host)
        effects += plan_head(hid, doc, settings)
        planned += 1
    effects += plan_resolves(host, settings, p.now)
    for hid, head, mark in due_schedules(host, p.now, settings):
        if host.store_get("heads", hid):
            effects.append(mark)
            continue
        effects += plan_head(hid, head, settings)
        effects.append(mark)
        planned += 1
    # forget heads older than KEEP_DAYS
    cutoff = p.now - KEEP_DAYS * 86400
    for state in ("done", "superseded"):
        for doc in host.store_query("heads", where={"state": state}, limit=200):
            if float(doc.get("seen") or 0) < cutoff:
                effects.append(fx.store_delete("heads", doc["_key"]))
    return mp.CampaignTickResult(effects=effects, message=f"{planned} commit(s) planned" if planned else "")


def commit_tick(p: mp.CampaignTickParams, host) -> mp.CampaignTickResult:
    """A commit's campaign: when every job has ended, mark it done and keep a summary for the console."""
    jobs = p.jobs
    if not jobs or any(j.state not in TERMINAL for j in jobs):
        return mp.CampaignTickResult()
    hid = (p.campaign.get("labels") or {}).get("head")
    results, logs_ = {}, {}
    for j in jobs:
        name = (j.labels or {}).get("job", j.job_key[:8])
        results[name] = (j.fields or {}).get("conclusion") if j.state == "done" else j.state
        if results[name] != "success":
            # a job that did not pass keeps its log's end next to the commit, so the console says why
            tail = str((j.fields or {}).get("log_tail") or "")
            if not tail and getattr(j, "result", None) is not None:
                tail = str((j.result.payload or {}).get("log_tail") or "")
            if not tail and j.state != "done":
                f = getattr(j, "failure", None) or {}
                tail = str(f.get("detail") or f.get("reason") or "")
            code = (j.fields or {}).get("exit_code")
            if code is None and getattr(j, "result", None) is not None:
                code = (j.result.payload or {}).get("exit_code")
            if isinstance(code, int) and code >= 0:
                # 128+N: killed by signal N (137 SIGKILL, 143 SIGTERM): says "stopped from outside" at a glance
                tail = (tail + f"\n[exit code {code}]").lstrip("\n")
            if tail:
                logs_[name] = tail[-HEAD_LOG_KEEP:]
    if logs_:
        each = min(HEAD_LOG_KEEP, HEAD_LOGS_MAX // len(logs_))
        logs_ = {k: v[-each:] for k, v in logs_.items()}
    effects = [fx.campaign_state(p.campaign["campaign_id"], "done")]
    head = host.store_get("heads", hid) if hid else None
    if head:
        ok = all(v == "success" for v in results.values())
        effects.append(fx.store_write("heads", hid, {**head, "state": "done", "results": results, "logs": logs_,
                                                      "ok": ok, "finished": p.now}))
    return mp.CampaignTickResult(effects=effects, message="done")


def tick(p: mp.CampaignTickParams, host, settings: dict) -> mp.CampaignTickResult:
    if p.campaign.get("campaign_id") == CONTROL:
        return control_tick(p, host, settings)
    if (p.campaign.get("labels") or {}).get("kind") == "resolve":
        return resolve_tick(p, host)
    return commit_tick(p, host)


# ---- operations -------------------------------------------------------------------------------------------------------

def op_effects(verb: str, params: dict, actor: str, host) -> tuple[str, list[mp.Effect]]:
    """(summary, effects) for an operation; raises ValueError with a message the console shows. Pure: the same
    store gives the same answer (a repeated rerun request writes the same record)."""
    if verb == "start":
        if host.store_get("state", "control"):
            return "CI is already running", []
        return "Start CI: watch GitHub and run jobs", [
            fx.campaign_create(CONTROL, "CI", priority=40, labels={"kind": "control"}),
            fx.store_write("state", "control", {"started_by": actor})]
    if verb == "stop":
        return "Stop CI (running jobs finish; nothing new starts)", [
            fx.effect("campaigns.update", campaign_id=CONTROL, state="paused")]
    if verb == "resume":
        return "Resume CI", [fx.effect("campaigns.update", campaign_id=CONTROL, state="running")]
    if verb in ("rerun", "approve"):
        hid = str(params.get("head", ""))
        head = host.store_get("heads", hid)
        if not head:
            raise ValueError("unknown commit")
        head = {k: v for k, v in head.items() if k != "_key"}
        if verb == "approve":
            if head["event"] != "pull_request" or head["private"]:
                raise ValueError("only public pull requests wait for approval")
            if head.get("state") != "waiting":
                raise ValueError("this commit is not waiting for approval")
            return f"Approve {head['repo']}@{head['sha'][:7]} to run on this fleet", [
                fx.store_write("heads", hid, {**head, "state": "new", "waiting": False, "approved_by": actor})]
        reruns = int(head.get("reruns") or 0) + 1
        nonce = f"rerun-{reruns}-{(head.get('nonce') or '')[:20]}"
        new = {**head, "nonce": nonce, "state": "new", "checks": {}, "requested_by": actor, "reruns": 0}
        for k in ("campaign", "results", "ok", "finished", "superseded_by"):
            new.pop(k, None)
        nid = head_id(new["repo"], new["event"], where_of(new), new["sha"], nonce)
        return f"Run {head['repo']}@{head['sha'][:7]} again", [
            fx.store_write("heads", nid, new), fx.store_write("heads", hid, {**head, "reruns": reruns})]
    if verb == "run":
        source = str(params.get("source", ""))
        try:
            entries = host.settings_get("git_sources")
        except Exception:                                  # noqa: BLE001 (an older host: no settings callback)
            entries = None
        if not gitsource.find(entries, source):
            raise ValueError(f"no git source named {source!r} (the setting git_sources); GitHub repositories run "
                             "from GitHub: use Run again on a commit")
        ref = str(params.get("ref") or "")
        only = sorted({str(x) for x in params.get("jobs") or []})
        rid = hashlib.sha256(json.dumps([source, ref, only]).encode()).hexdigest()[:32]
        prev = _plain(host.store_get("requests", rid))
        if prev.get("state") in ("new", "resolving"):
            return f"{source} is already queued to run", []
        count = int(prev.get("count") or 0) + 1
        what = f"{source}@{ref or 'default branch'}" + (f" ({', '.join(only)})" if only else "")
        return f"Run {what} now", [fx.store_write("requests", rid, {
            "source": source, "ref": ref, "jobs": only, "actor": actor, "state": "new", "count": count,
            "nonce": f"run-{count}-{rid[:8]}"})]
    if verb == "cancel":
        hid = str(params.get("head", ""))
        head = host.store_get("heads", hid)
        if not head or not head.get("campaign"):
            raise ValueError("nothing to cancel")
        return f"Cancel {head['repo']}@{head['sha'][:7]}", [fx.effect("campaigns.cancel", campaign_id=head["campaign"])]
    raise ValueError(f"unknown operation {verb}")


# ---- the compulsory comparing stage -------------------------------------------------------------------------------------

def golden_digest() -> str:
    return selftest.expected_digest()


def evaluate(p: mp.ResultEvaluateParams) -> mp.ResultEvaluateResult:
    payload = (p.result or {}).get("payload") or {}
    if payload.get("resolve"):
        conclusion = "failure" if payload.get("error") else "success"
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return mp.ResultEvaluateResult(verdict="accept", value=1.0 if conclusion == "success" else 0.0, digest=digest,
                                       digest_version=1,
                                       fields={"conclusion": conclusion, "passed": 0.0,
                                               "seconds": float(payload.get("seconds") or 0),
                                               "node": str(payload.get("node") or "")},
                                       summary={"conclusion": conclusion})
    if "selftest" in payload:
        d = str(payload.get("digest", ""))
        if d != golden_digest():
            return mp.ResultEvaluateResult(verdict="reject", reason="ci/selftest_mismatch", digest=d, digest_version=1)
        return mp.ResultEvaluateResult(verdict="accept", value=1.0, digest=d, digest_version=1,
                                       fields={"conclusion": "success", "passed": 1.0, "seconds": 0.0, "node": ""},
                                       summary={"selftest": "ok"})
    conclusion = payload.get("conclusion")
    if conclusion not in ("success", "failure", "cancelled", "timed_out", "neutral", "skipped", "action_required"):
        return mp.ResultEvaluateResult(verdict="reject", reason="ci/no_conclusion")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return mp.ResultEvaluateResult(verdict="accept", value=1.0 if conclusion == "success" else 0.0, digest=digest,
                                   digest_version=1,
                                   fields={"conclusion": conclusion, "passed": 1.0 if conclusion == "success" else 0.0,
                                           "seconds": float(payload.get("seconds") or 0),
                                           "node": str(payload.get("node") or ""),
                                           "log_tail": str(payload.get("log_tail") or "")[-LOG_KEEP:],
                                           "exit_code": payload["exit_code"] if isinstance(payload.get("exit_code"), int)
                                           else -1},
                                   summary={"conclusion": conclusion})

