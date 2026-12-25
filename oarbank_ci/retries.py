"""A limit on how often a node hands the same job back.

A job the node could not run ends "transient", and Oarbank queues it again without counting: right for a passing
problem, but a lasting one would repeat every few seconds for as long as nobody looks. So each node remembers, in the
module's data directory, how often it handed a job back, and past the limit the job fails and says why.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

# The node is only busy, or its owner switched something off: the job waits for as long as that takes.
WAITING = {"ci/network_disabled", "ci/broker_network_disabled", "ci/host_session_unavailable"}
# A checkout that fails for another reason than the network: a few tries are enough.
QUICK = {"ci/checkout_failed": 3}
TRIES, FOR_S = 5, 1800              # everything else: at least this many tries, over at least this long
STALE_S = 6 * 3600                  # an entry not touched for this long is from an earlier run of the job


def _file(data: Path, payload: dict) -> Path:
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
    return data / "retries" / f"{key}.json"


def give_up(data: Path, payload: dict, code: str, now: float | None = None) -> str | None:
    """Count one more failed try. The reason to stop, or None to try again."""
    if code in WAITING:
        return None
    now = time.time() if now is None else now
    f = _file(data, payload)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        for old in f.parent.iterdir():
            if now - old.stat().st_mtime > STALE_S:
                old.unlink(missing_ok=True)
        try:
            first, n = json.loads(f.read_text())
        except (OSError, ValueError, TypeError):
            first, n = now, 0
        n += 1
        if (code in QUICK and n >= QUICK[code]) or (n >= TRIES and now - first >= FOR_S):
            f.unlink(missing_ok=True)
            return f"This node tried {n} times in {max(1, round((now - first) / 60))} min and could not run it"
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps([first, n]))
        os.replace(tmp, f)
        os.utime(f, (now, now))
    except OSError:
        pass                                             # no memory of it: try again, as before
    return None


def forget(data: Path, payload: dict):
    try:
        _file(data, payload).unlink(missing_ok=True)
    except OSError:
        pass
