#!/usr/bin/env python3
"""Size each Mac for CI from its own RAM and cores, as Oarbank node settings.

Run it on the coordinator host (it reads the fleet through the coordinator's own Python and API client, and writes
with the `oarbank` CLI, so every change is audited with a reason):

    python3 scripts/size-nodes.py            # print the plan
    python3 scripts/size-nodes.py --apply    # set it

Per node (RAM and physical cores = performance + efficiency/2, from the node's facts):

    mem_gb    = RAM x mem_frac, rounded down to 0.5 GB, at least --min-mem, and at most --limit-mem for that node
    cpu_cores = min(max_cores, floor(mem_gb / gb_per_core), floor(physical cores / 2)), at least 1
    vm_mem_gb = RAM / 16, between 4 and 8 GB   (Oarbank's container VM)

`mem_gb` and `cpu_cores` are Oarbank caps: the most CI may take there. Oarbank still never gives jobs memory the
machine's own apps are using. Use --limit-mem for a node whose other work needs its memory (for example a miner with
a memory guard), and --skip for nodes CI must not touch.
"""
from __future__ import annotations

import argparse
import math
import subprocess
import sys

OARBANK = "/usr/local/bin/oarbank"
COORD_PY = ("/Library/Oarbank/Coordinator/current/python/bin/python3",
            "/opt/oarbank/coordinator-builds/current/python/bin/python3")
FLEET = "import json; from oarbank.cli import main as m; print(json.dumps(m.api('GET', '/api/v1/fleet')))"


def fleet() -> dict:
    """The coordinator's /api/v1/fleet, read with its own API client (this script never imports Oarbank core)."""
    import json
    import os
    py = next((p for p in COORD_PY if os.path.exists(p)), None)
    if not py:
        sys.exit("no Oarbank coordinator here: run this on the coordinator host")
    r = subprocess.run([py, "-c", FLEET], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"reading the fleet failed: {r.stderr.strip()[-300:]}")
    return json.loads(r.stdout)


def plan_for(ram_gb: float, perf: int, eff: int, limit: float | None, a) -> dict:
    mem = max(math.floor(ram_gb * a.mem_frac * 2) / 2, a.min_mem)
    if limit is not None:
        mem = min(mem, limit)
    phys = perf + eff / 2
    cores = max(1, min(a.max_cores, math.floor(mem / a.gb_per_core), math.floor(phys / 2)))
    vm = min(8, max(4, round(ram_gb / 16)))
    return {"mem_gb": mem, "cpu_cores": cores, "vm_mem_gb": vm}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="set the values (default: print the plan only)")
    ap.add_argument("--nodes", help="only these hostnames, comma-separated")
    ap.add_argument("--skip", default="", help="hostnames to leave alone, comma-separated")
    ap.add_argument("--limit-mem", action="append", default=[], metavar="HOST=GB",
                    help="at most this much CI memory on HOST (repeatable; HOST may be * for every node)")
    ap.add_argument("--mem-frac", type=float, default=0.19, help="share of RAM CI may use (default 0.19)")
    ap.add_argument("--min-mem", type=float, default=6.0,
                    help="CI memory on every node at least (default 6 GB: one Mac CI job)")
    ap.add_argument("--gb-per-core", type=float, default=1.5, help="memory per parallel compile (default 1.5)")
    ap.add_argument("--max-cores", type=int, default=8)
    ap.add_argument("--reason", default="CI sizing from each node's RAM and cores (scripts/size-nodes.py)")
    a = ap.parse_args(argv)
    limits = {}
    for item in a.limit_mem:
        host, _, gb = item.partition("=")
        limits[host] = float(gb)
    only = set(filter(None, (a.nodes or "").split(",")))
    skip = set(filter(None, a.skip.split(",")))
    rows = []
    for n in fleet()["nodes"]:
        host = n["hostname"]
        if (only and host not in only) or host in skip:
            continue
        f = n.get("facts") or {}
        cpu, ram = f.get("cpu") or {}, f.get("memory_gb")
        if not ram or not cpu.get("perf_cores"):
            print(f"{host}: no RAM or core facts yet, skipped")
            continue
        limit = limits.get(host, limits.get("*"))
        rows.append((host, ram, cpu["perf_cores"], cpu.get("eff_cores", 0),
                     plan_for(ram, cpu["perf_cores"], cpu.get("eff_cores", 0), limit, a)))
    print(f"{'node':<16} {'RAM':>6} {'cores':>7}  {'CI mem':>7} {'CI cores':>8} {'VM':>5}")
    for host, ram, perf, eff, p in rows:
        print(f"{host:<16} {ram:>5.0f}G {perf}P+{eff}E  {p['mem_gb']:>6}G {p['cpu_cores']:>8} {p['vm_mem_gb']:>4}G")
    if not a.apply:
        print("\nplan only: add --apply to set it")
        return 0
    failed = 0
    for host, *_, p in rows:
        for key, val in p.items():
            r = subprocess.run([OARBANK, "settings", "set", key, str(val), "--node", host, "--yes",
                                "--reason", a.reason],
                               capture_output=True, text=True)
            ok = r.returncode == 0
            failed += not ok
            print(f"{host} {key}={val}: {'ok' if ok else (r.stderr or r.stdout).strip()[-200:]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
