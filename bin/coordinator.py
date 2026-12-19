"""oarbank-ci, coordinator side (module protocol 1). The logic lives in oarbank_ci/planner.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from oarbank_sdk import module_protocol as mp  # noqa: E402
from oarbank_sdk.server import Module  # noqa: E402

from oarbank_ci import MODULE_ID, VERSION, planner, selftest  # noqa: E402

SETTING_KEYS = ("lanes", "quiet_cpu", "git_sources", "git_resolve_on")
module = Module(MODULE_ID, VERSION, features=("campaign.tick.results",))   # resolve jobs: tick reads their payload


def _settings(ctx, campaign: dict | None = None) -> dict:
    s = dict((campaign or {}).get("settings") or {})
    for k in SETTING_KEYS:
        if k not in s:
            try:
                s[k] = ctx.host.settings_get(k)
            except Exception:                 # noqa: BLE001 (an older host without the callback: defaults)
                s[k] = None
    return {k: v for k, v in s.items() if v is not None}


@module.verb("params.check")
def params_check(p: mp.ParamsCheckParams, ctx) -> mp.ParamsCheckResult:
    # Campaigns are created by the module itself; by hand, only the self-test can be started.
    if p.params not in ({}, {"selftest": True}):
        return mp.ParamsCheckResult(ok=False, errors=[mp.Issue(
            path="/", message="CI campaigns start from GitHub or a git source (Run now); by hand, only {\"selftest\": true}", code="ci/params")])
    return mp.ParamsCheckResult(ok=True, normalized_params={"selftest": True})


@module.verb("job.plan")
def job_plan(p: mp.JobPlanParams, ctx) -> mp.JobPlanResult:
    return mp.JobPlanResult(jobs=[mp.PlanItem(key_inputs={"selftest": selftest.EXPECTED}, stages=["selftest"])])


@module.verb("spec.build")
def spec_build(p: mp.SpecBuildParams, ctx) -> mp.SpecBuildResult:
    return mp.SpecBuildResult(specs=[mp.BuiltSpec(key_inputs=j.key_inputs, spec_version=1, stages=[
        mp.StageSpec(stage="selftest", payload={"selftest": True})]) for j in p.jobs])


@module.verb("result.evaluate")
def result_evaluate(p: mp.ResultEvaluateParams, ctx) -> mp.ResultEvaluateResult:
    return planner.evaluate(p)


@module.verb("result.merge")
def result_merge(p: mp.ResultMergeParams, ctx) -> mp.ResultMergeResult:
    # Every CI job runs exactly one standalone stage, so there is never a chain to merge: pass it through.
    envelopes = list(p.stages.values())
    return mp.ResultMergeResult(result=envelopes[-1] if envelopes else {})


@module.verb("golden.list")
def golden_list(p: mp.GoldenListParams, ctx) -> mp.GoldenListResult:
    return mp.GoldenListResult(goldens=[mp.Golden(name="selftest", key_inputs={"selftest": selftest.EXPECTED},
                                                  stages=["selftest"],
                                                  expected={"digest": selftest.EXPECTED, "digest_version": 1})])


@module.verb("workload.report")
def workload_report(p: mp.WorkloadReportParams, ctx) -> mp.WorkloadReportResult:
    return planner.on_report(p)


@module.verb("campaign.tick")
def campaign_tick(p: mp.CampaignTickParams, ctx) -> mp.CampaignTickResult:
    return planner.tick(p, ctx.host, _settings(ctx, p.campaign))


def _op(p, ctx):
    return planner.op_effects(p.verb, p.params or {}, p.actor, ctx.host)


@module.verb("op.plan")
def op_plan(p: mp.OpPlanParams, ctx) -> mp.OpPlanResult:
    try:
        summary, effects = _op(p, ctx)
    except ValueError as e:
        return mp.OpPlanResult(summary=f"Not possible: {e}"[:500])
    return mp.OpPlanResult(summary=summary[:500], effects=effects)


@module.verb("op.apply")
def op_apply(p: mp.OpApplyParams, ctx) -> mp.OpApplyResult:
    try:
        summary, effects = _op(p, ctx)
    except ValueError as e:
        return mp.OpApplyResult(response="errors", errors=[mp.Issue(path="/", message=str(e), code="ci/op")])
    return mp.OpApplyResult(effects=effects, response="refresh", message=summary[:500])


if __name__ == "__main__":
    module.run()
