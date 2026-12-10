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
"""
from __future__ import annotations

import hashlib
import json

from oarbank_sdk import effects as fx
from oarbank_sdk import keys
from oarbank_sdk import module_protocol as mp

from . import COMPAT, MODULE_ID, cron, selftest
from .config import LANES

CONTROL = "c_ci"
PRIORITY = {"pull_request": 30, "manual": 30, "push": 20, "schedule": 10}
LANE_STAGE = {"linux": "linux", "macos": "macos", "vm": "vm"}
# quiet jobs go to run-to-completion stages: admitted only at full speed, never slowed, released and requeued if
# host protection has to act (core 2.12)
QUIET_STAGE = {"linux": "linux_quiet", "macos": "macos_quiet"}
DEFAULT_RESOURCES = {"linux": (4.0, 6.0), "macos": (4.0, 8.0), "vm": (4.0, 10.0)}
KEEP_DAYS = 30
MAX_HEADS_PER_TICK = 50
TERMINAL = {"done", "failed", "quarantined", "cancelled"}


def head_id(repo: str, event: str, where: str, sha: str, nonce: str = "") -> str:
    return hashlib.sha256(f"{repo}\0{event}\0{where}\0{sha}\0{nonce}".encode()).hexdigest()[:32]


def campaign_id(hid: str) -> str:
    return "c_" + hid[:30]


def ref_key(repo: str, event: str, where: str) -> str:
    return hashlib.sha256(f"{repo}\0{event}\0{where}".encode()).hexdigest()[:32]


def where_of(doc: dict) -> str:
    return f"pr/{doc['pr']}" if doc.get("pr") else f"branch/{doc.get('ref', '')}"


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
            jobs.append([str(name), lane, int(timeout_s), int(bool(quiet)), float(cpu or 0), float(mem or 0)])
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
                    "quiet": int(bool(quiet)), "ref": str(e.data.get("ref", "")), "sha": str(e.data.get("sha", "")),
                    "private": bool(e.data.get("private")), "installation": int(e.data.get("installation") or 0),
                    "at": e.t}))
                kept += 1
        else:
            skipped += 1
    msg = f"{kept} record(s)" + (f", {skipped} skipped" if skipped else "")
    return mp.WorkloadReportResult(effects=effects, message=msg)


# ---- planning ---------------------------------------------------------------------------------------------------------

def resources_for(lane: str, cpu: float, mem: float, quiet: bool, settings: dict) -> dict:
    d_cpu, d_mem = DEFAULT_RESOURCES[lane]
    lanes = settings.get("lanes") or {}
    d_cpu = float(lanes.get(lane, {}).get("cpu", d_cpu))
    d_mem = float(lanes.get(lane, {}).get("mem_gb", d_mem))
    cpu, mem = cpu or d_cpu, mem or d_mem
    if quiet:
        # Run-to-completion keeps protection off the job; reserving a whole node's cores also keeps other CI jobs from
        # running beside it, so its timings are its own.
        cpu = max(cpu, float(settings.get("quiet_cpu", 12)))
    return {"cpu": cpu, "mem_gb": mem}


def plan_head(hid: str, head: dict, settings: dict) -> list[mp.Effect]:
    """Effects for one new head: its campaign, its jobs and the bookkeeping."""
    cid = campaign_id(hid)
    if head.get("config_error"):
        # The watcher already failed the `config` check; nothing to run.
        return [fx.store_write("heads", hid, {**head, "state": "done", "campaign": None, "summary": "config error"})]
    items = []
    for name, lane, timeout_s, quiet, cpu, mem in head["jobs"]:
        stage = QUIET_STAGE.get(lane, LANE_STAGE[lane]) if quiet else LANE_STAGE[lane]
        spec = {"repo": head["repo"], "sha": head["sha"], "ref": head["ref"], "pr": head["pr"], "event": head["event"],
                "job": name, "lane": lane, "private": head["private"], "installation": head["installation"],
                "check_run_id": head["checks"].get(name), "head_repo": head.get("head_repo"),
                "quiet": bool(quiet), "nonce": head.get("nonce", "")}
        items.append(fx.job(job_key_for(head, name, stage), spec, stage=stage,
                            resources=resources_for(lane, cpu, mem, bool(quiet), settings),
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


def due_schedules(host, now: float) -> list[tuple[str, dict, mp.Effect]]:
    out = []
    for doc in host.store_query("schedules", limit=500):
        key = doc.get("_key")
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
        hid = head_id(head["repo"], "schedule", where_of(head), head["sha"], head["nonce"])
        rest = {k: v for k, v in doc.items() if k != "_key"}
        out.append((hid, head, fx.store_write("schedules", key, {**rest, "last_run": fire})))
    return out


def control_tick(p: mp.CampaignTickParams, host, settings: dict) -> mp.CampaignTickResult:
    effects: list[mp.Effect] = []
    planned = 0
    for doc in host.store_query("heads", where={"state": "new"}, limit=MAX_HEADS_PER_TICK):
        hid = doc.pop("_key")
        effects += supersede(hid, doc, host)
        effects += plan_head(hid, doc, settings)
        planned += 1
    for hid, head, mark in due_schedules(host, p.now):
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
    results = {}
    for j in jobs:
        name = (j.labels or {}).get("job", j.job_key[:8])
        results[name] = j.fields.get("conclusion") if j.state == "done" else j.state
    effects = [fx.campaign_state(p.campaign["campaign_id"], "done")]
    head = host.store_get("heads", hid) if hid else None
    if head:
        ok = all(v == "success" for v in results.values())
        effects.append(fx.store_write("heads", hid, {**head, "state": "done", "results": results,
                                                      "ok": ok, "finished": p.now}))
    return mp.CampaignTickResult(effects=effects, message="done")


def tick(p: mp.CampaignTickParams, host, settings: dict) -> mp.CampaignTickResult:
    if p.campaign.get("campaign_id") == CONTROL:
        return control_tick(p, host, settings)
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
                                           "node": str(payload.get("node") or "")},
                                   summary={"conclusion": conclusion})

