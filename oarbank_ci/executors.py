"""Where a job's commands run. The runner itself stays in Oarbank's sandbox and holds the GitHub token; an executor
runs the checkout step (with a read-only token) and then the job's own commands (without any token or secret).

- `ContainerExecutor` (lane linux): a fresh container per step through the agent's broker. The checkout lands in the
  job's work directory, mounted at /w/src; caches are the module's per-node data directory.
- `HostSessionExecutor` (lane macos): a dedicated local account on the node, outside the sandbox, through the core
  feature "host sessions" (requested from Oarbank core; see docs/design.md). Until a node offers it, jobs on this lane
  fail over to another node and finally report that no node can run them.
- `VMExecutor` (lane vm): a throwaway macOS VM cloned from a golden image with Lume, driven from a host session.

`LocalExecutor` runs steps as plain subprocesses. It exists for tests and for `oarbank-ci run-local`, never inside
Oarbank.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


NETWORK_REFUSALS = {
    "network_not_granted": "the module's open-network grant for containers is not approved (oarbank module approve)",
    "network_disabled": "the owner turned open networking off on this node (oarbank open-network resume)",
}


class InfraError(RuntimeError):
    """The node couldn't run the step (not the job's fault): the runner exits 75 so Oarbank retries elsewhere."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


@dataclass
class StepResult:
    exit_code: int | None            # None: timed out
    seconds: float


CHECKOUT_SCRIPT = r'''
set -euo pipefail
url="${OARBANK_CI_GIT_BASE:-https://github.com}/${OARBANK_CI_REPO}.git"
m="${OARBANK_CI_MIRRORS}/$(printf '%s' "$OARBANK_CI_REPO" | tr '/' '_').git"
# The token goes to git through its environment config (not argv, which other accounts can see) and only for the
# git server's URL; it is not written into the checkout.
if [ -n "${OARBANK_CI_GIT_TOKEN:-}" ]; then
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.${OARBANK_CI_GIT_BASE:-https://github.com}/.extraheader"
  export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$OARBANK_CI_GIT_TOKEN" | base64 | tr -d '\n')"
fi
unset OARBANK_CI_GIT_TOKEN
mkdir -p "$OARBANK_CI_MIRRORS"
[ -d "$m" ] || git init -q --bare "$m"
for i in 1 2 3; do
  if git -C "$m" fetch -q --prune --no-tags "$url" '+refs/heads/*:refs/heads/*' \
     && git -C "$m" fetch -q --no-tags "$url" "$OARBANK_CI_SHA"; then break; fi
  [ "$i" = 3 ] && exit 75
  sleep $((i * 5))
done
rm -rf "$OARBANK_CI_SRC"
git clone -q --no-checkout "$m" "$OARBANK_CI_SRC"
git -C "$OARBANK_CI_SRC" remote set-url origin "$url"
git -C "$OARBANK_CI_SRC" -c advice.detachedHead=false checkout -q --detach "$OARBANK_CI_SHA"
if [ "${OARBANK_CI_SUBMODULES:-1}" = 1 ] && [ -f "$OARBANK_CI_SRC/.gitmodules" ]; then
  git -C "$OARBANK_CI_SRC" -c protocol.file.allow=never submodule update -q --init --recursive
fi
git -C "$OARBANK_CI_SRC" log -1 --format='checked out %H (%s)'
'''


def job_script(setup: list[str], run: str) -> str:
    """The job's shell: profile setup, then its own command, in one bash with -e and pipefail."""
    parts = ["set -eo pipefail", "cd \"$OARBANK_CI_SRC\""]
    for s in setup:
        parts.append(s)
    parts.append(f"echo '::: {run.splitlines()[0][:200]}' ")
    parts.append(run)
    return "\n".join(parts) + "\n"


class LocalExecutor:
    """Plain subprocesses (tests, `oarbank-ci run-local`)."""
    lane = "local"

    def __init__(self, workdir: Path, cache: Path):
        self.workdir, self.cache = workdir, cache
        self.src = workdir / "src"

    def env_base(self) -> dict:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.workdir / "home"),
                "LANG": "en_US.UTF-8", "CI": "true", "OARBANK_CI": "1", "OARBANK_CI_SRC": str(self.src),
                "OARBANK_CI_CACHE": str(self.cache), "OARBANK_CI_MIRRORS": str(self.cache / "mirrors"),
                "TMPDIR": str(self.workdir / "tmp")}

    def _run(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        (self.workdir / "home").mkdir(parents=True, exist_ok=True)
        (self.workdir / "tmp").mkdir(parents=True, exist_ok=True)
        start = time.time()
        with open(log, "ab") as out:
            p = subprocess.Popen(["/bin/bash", "-c", script], env={**self.env_base(), **env}, cwd=str(self.workdir),
                                 stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = p.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                return StepResult(None, time.time() - start)
        return StepResult(code, time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, log, timeout_s)

    def run(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        return self._run(script, env, log, timeout_s)

    def cleanup(self):
        pass


def _kill_group(p: subprocess.Popen):
    import signal
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


class ContainerExecutor:
    """Lane linux: each step is a fresh container from the job's image (digest-pinned, approved with the module)."""
    lane = "linux"
    SRC, LOGS = "/w/src", "/w/logs"

    def __init__(self, image: str, caches: list[dict], cpus: float | None = None, mem_gb: float | None = None):
        from oarbank_sdk import broker
        if not broker.available():
            raise InfraError("ci/no_containers", "this node offers no container runtime to the module")
        self.broker, self.image, self.caches = broker, image, caches
        self.cpus, self.mem_gb = cpus, mem_gb

    def _mounts(self, with_caches: bool) -> list:
        m = [self.broker.Mount("src", self.SRC), self.broker.Mount("logs", self.LOGS)]
        m.append(self.broker.Mount("data:mirrors", "/w/mirrors"))
        if with_caches:
            for c in self.caches:
                m.append(self.broker.Mount(f"data:cache/{c['name']}", c["path"]))
        return m

    def _run(self, script: str, env: dict, timeout_s: float, with_caches: bool) -> StepResult:
        start = time.time()
        wrapped = f"exec >>{self.LOGS}/job.log 2>&1\n{script}"
        try:
            r = self.broker.run(self.image, ["bash", "-c", wrapped], mounts=self._mounts(with_caches),
                                platform="linux/arm64" if os.uname().machine in ("arm64", "aarch64") else "linux/amd64",
                                env={"CI": "true", "OARBANK_CI": "1", "OARBANK_CI_SRC": self.SRC,
                                     "OARBANK_CI_MIRRORS": "/w/mirrors", **env},
                                workdir="/w", network=True, timeout_s=timeout_s, cpus=self.cpus, mem_gb=self.mem_gb)
        except self.broker.BrokerError as e:
            if e.code in ("timeout", "timed_out"):
                return StepResult(None, time.time() - start)
            raise InfraError(f"ci/broker_{e.code}", NETWORK_REFUSALS.get(e.code, e.detail)) from None
        if r.extra.get("timed_out"):
            return StepResult(None, time.time() - start)
        return StepResult(r.exit_code, time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, timeout_s, with_caches=False)

    def run(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        return self._run(script, env, timeout_s, with_caches=True)

    def cleanup(self):
        pass


class HostSessionExecutor:
    """Lane macos: steps run as the node's CI account in its own user session (core feature "host sessions").

    The broker verb and its fields follow the proposal agreed with Oarbank core (`host_session.run`: argv, cwd, env,
    timeout_s -> exit_code, timed_out). This class is the only place that knows them."""
    lane = "macos"

    def __init__(self, workdir: Path, data_dir: Path):
        from oarbank_sdk import broker
        if not broker.available():
            raise InfraError("ci/no_host_session", "this node's agent offers no broker")
        self.broker, self.workdir, self.data = broker, workdir, data_dir
        try:
            st = broker.status()
        except broker.BrokerError as e:
            raise InfraError("ci/no_host_session", e.detail) from None
        if not (st.get("host_session") or {}).get("available"):
            raise InfraError("ci/no_host_session", "this node has no host sessions (needs Oarbank core with "
                                                   "host sessions, granted for this module)")

    def env_base(self) -> dict:
        return {"CI": "true", "OARBANK_CI": "1", "OARBANK_CI_SRC": str(self.workdir / "src"),
                "OARBANK_CI_CACHE": str(self.data / "cache"), "OARBANK_CI_MIRRORS": str(self.data / "mirrors")}

    def _run(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        start = time.time()
        wrapped = f"exec >>{shlex.quote(str(log))} 2>&1\n{script}"
        try:
            r = self.broker._call({"op": "host_session.run", "argv": ["/bin/bash", "-c", wrapped], "cwd": ".",
                                   "env": {**self.env_base(), **env}, "timeout_s": timeout_s}, timeout_s + 120)
        except self.broker.BrokerError as e:
            raise InfraError(f"ci/host_session_{e.code}", e.detail) from None
        if r.get("timed_out"):
            return StepResult(None, time.time() - start)
        return StepResult(int(r.get("exit_code", 1)), time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, log, timeout_s)

    def run(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        return self._run(script, env, log, timeout_s)

    def cleanup(self):
        pass


SIMULATOR_SETUP = r'''
if [ -n "${OARBANK_CI_SIMULATOR_TYPE:-}" ]; then
  _rt="$(xcrun simctl list runtimes -j | /usr/bin/python3 -c 'import json,sys; r=[x for x in json.load(sys.stdin)["runtimes"] if x.get("isAvailable") and x.get("platform","")=="iOS"]; print(sorted(r,key=lambda x:[int(p) for p in x["version"].split(".")])[-1]["identifier"] if r else "")')"
  [ -n "$_rt" ] || { echo "no iOS simulator runtime on this node"; exit 75; }
  _dt="$(xcrun simctl list devicetypes -j | /usr/bin/python3 -c 'import json,sys,os; w=os.environ["OARBANK_CI_SIMULATOR_TYPE"]; d=[x for x in json.load(sys.stdin)["devicetypes"] if x["name"]==w]; print(d[0]["identifier"] if d else "")')"
  [ -n "$_dt" ] || { echo "simulator type '$OARBANK_CI_SIMULATOR_TYPE' is not available on this node"; exit 2; }
  export OARBANK_CI_SIMULATOR_ID="$(xcrun simctl create "oarci-${OARBANK_CI_JOB_ID}" "$_dt" "$_rt")"
  trap 'xcrun simctl shutdown "$OARBANK_CI_SIMULATOR_ID" >/dev/null 2>&1; xcrun simctl delete "$OARBANK_CI_SIMULATOR_ID" >/dev/null 2>&1' EXIT
  xcrun simctl boot "$OARBANK_CI_SIMULATOR_ID"
  xcrun simctl bootstatus "$OARBANK_CI_SIMULATOR_ID" -b >/dev/null
  echo "simulator $OARBANK_CI_SIMULATOR_TYPE ready: $OARBANK_CI_SIMULATOR_ID"
fi
# leftovers of jobs that were killed: older than two hours
xcrun simctl list devices -j 2>/dev/null | /usr/bin/python3 -c '
import json,sys,subprocess
for rt in json.load(sys.stdin).get("devices",{}).values():
    for d in rt:
        if d["name"].startswith("oarci-") and d["name"] != "oarci-'"${OARBANK_CI_JOB_ID}"'" and d.get("state")=="Shutdown":
            subprocess.run(["xcrun","simctl","delete",d["udid"]])
' >/dev/null 2>&1 || true
'''

XCODE_CHECK = r'''
_xv="$(xcodebuild -version 2>/dev/null | awk 'NR==1{print $2}')"
[ -n "$_xv" ] || { echo "Xcode is not installed or not selected on this node (xcode-select -p)"; exit 2; }
/usr/bin/python3 - "$_xv" "$OARBANK_CI_XCODE" <<'PY' || exit 2
import re, sys
have, want = sys.argv[1], sys.argv[2]
def v(s): return tuple(int(x) for x in re.findall(r"\d+", s)[:3])
ok = True
for c in [c.strip() for c in want.split(",") if c.strip()]:
    m = re.match(r"^(>=|<=|==|>|<)?\s*([\d.]+)$", c)
    if not m:
        print(f"xcode: cannot read {c!r}"); sys.exit(1)
    op, ver = m.group(1), v(m.group(2))
    h = v(have)
    if op is None: ok &= h[:len(ver)] == ver
    elif op == ">=": ok &= h >= ver
    elif op == "<=": ok &= h[:len(ver)] <= ver
    elif op == ">": ok &= h > ver
    elif op == "<": ok &= h < ver
    else: ok &= h[:len(ver)] == ver
if not ok:
    print(f"this node has Xcode {have}; the job asks for {want}"); sys.exit(1)
print(f"Xcode {have}")
PY
'''

VM_RUN = r'''
set -euo pipefail
name="oarci-${OARBANK_CI_JOB_ID}"
st=(); [ -n "${OARBANK_CI_VM_STORAGE:-}" ] && st=(--storage "$OARBANK_CI_VM_STORAGE")
# leftovers of jobs whose runner was killed: stopped oarci-* clones
lume ls -f json 2>/dev/null | /usr/bin/python3 -c '
import json,sys
d=json.load(sys.stdin); d=d if isinstance(d,list) else d.get("vms",[])
for v in d:
    n=v.get("name","")
    if n.startswith("oarci-") and str(v.get("status","")).lower() in ("stopped","shutdown","off"): print(n)
' 2>/dev/null | while read -r old; do [ "$old" = "$name" ] || lume delete "$old" --force ${st[@]+"${st[@]}"} >/dev/null 2>&1 || true; done
lume clone "$OARBANK_CI_VM_IMAGE" "$name" ${OARBANK_CI_VM_STORAGE:+--source-storage "$OARBANK_CI_VM_STORAGE" --dest-storage "$OARBANK_CI_VM_STORAGE"}
cleanup() { lume stop "$name" ${st[@]+"${st[@]}"} >/dev/null 2>&1 || true; lume delete "$name" --force ${st[@]+"${st[@]}"} >/dev/null 2>&1 || true; }
trap cleanup EXIT
lume run "$name" --no-display ${st[@]+"${st[@]}"} >/dev/null 2>&1 &
for i in $(seq 1 120); do ip="$(lume get "$name" -f json ${st[@]+"${st[@]}"} 2>/dev/null | /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("ipAddress") or "")' 2>/dev/null || true)"; [ -n "$ip" ] && nc -z "$ip" 22 2>/dev/null && break; sleep 2; done
[ -n "${ip:-}" ] || { echo "the VM did not come up"; exit 75; }
ssh_opts=(-i "$OARBANK_CI_VM_KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes)
rsync -a -e "ssh ${ssh_opts[*]}" "$OARBANK_CI_SRC/" "$OARBANK_CI_VM_USER@$ip:src/"
ssh "${ssh_opts[@]}" "$OARBANK_CI_VM_USER@$ip" "cd src && OARBANK_CI_SRC=\$HOME/src bash -s" < "$OARBANK_CI_VM_SCRIPT"
'''
