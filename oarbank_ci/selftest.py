"""The module's deterministic self-test: the stage `selftest`, which certifies a node (every module needs one
comparing stage with goldens). It parses reference configs, evaluates cron expressions and trust decisions, and
digests the answers. A node whose Python or bundle gives a different digest is not trusted to run CI."""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from . import config, cron, policy

SAMPLE = '''
version = 1
branches = ["main", "release/*"]
profiles = ["rust"]
env = { CARGO_TERM_COLOR = "always" }

[[job]]
name = "test"
lane = "linux"
run = "cargo test --locked"
timeout = "40m"

[[job]]
name = "apple"
lane = "macos"
xcode = ">=27, <28"
simulator = "iPhone 17 Pro"
run = "xcodebuild test"

[[job]]
name = "drift"
lane = "vm"
schedule = "23 7 * * mon"
on = ["schedule", "manual"]
run = "ci/drift.sh"

[[job]]
name = "latency"
lane = "linux"
run = "cargo run --release --example probe"
timeout = "10m"
quiet = true
'''

CRONS = ["23 7 * * 1", "*/15 * * * *", "0 0 1,15 * *", "0 9-17/2 * * mon-fri", "30 3 * jan,jul sun"]


def answers() -> dict:
    cfg = config.parse(SAMPLE)
    start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    hits = {}
    for expr in CRONS:
        n, t = 0, start
        for _ in range(0, 60 * 24 * 14, 7):              # every 7th minute of two weeks
            n += cron.matches(expr, t)
            t += dt.timedelta(minutes=7)
        hits[expr] = n
    heads = [
        policy.Head("o/r", True, "a" * 40, "pull_request", "f", 1, "x/r", "NONE"),
        policy.Head("o/r", False, "b" * 40, "pull_request", "f", 2, "o/r", "COLLABORATOR"),
        policy.Head("o/r", False, "c" * 40, "pull_request", "f", 3, "x/r", "OWNER"),
        policy.Head("o/r", False, "d" * 40, "pull_request", "f", 4, "x/r", "NONE", frozenset({"d" * 40})),
        policy.Head("o/r", False, "e" * 40, "push", "main"),
    ]
    decisions = [[policy.decide(h).run, policy.decide(h, "approval").run] for h in heads]
    return {"jobs": [j.compact() for j in cfg.jobs], "on": [list(j.on) for j in cfg.jobs], "cron": hits,
            "policy": decisions}


def digest() -> str:
    return hashlib.sha256(json.dumps(answers(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# The golden answer. tests/test_selftest.py checks that this, goldens/selftest.json and digest() agree.
EXPECTED = "0665f762ee7b31c33e4ffaa7b6ab06b66e7ec3dbbfba21ea5b23266789de69e4"


def expected_digest() -> str:
    return EXPECTED
