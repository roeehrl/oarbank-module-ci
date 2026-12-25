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

from .gitsource import GIT_AUTH

NETWORK_REFUSALS = {
    "network_not_granted": "the module's open-network grant for containers is not approved (oarbank module approve)",
    "network_disabled": "the owner turned open networking off on this node (oarbank open-network resume)",
}


GUEST_IMAGE = "xcode"             # the one macOS guest image the manifest names; the owner builds it on each Mac


class InfraError(RuntimeError):
    """The node couldn't run the step (not the job's fault): the runner exits 75 so Oarbank retries elsewhere."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class NotGranted(InfraError):
    """The job may not do what it needs: its stage has no guest, or its image is not approved or not listed. No retry
    changes that, so the job fails, once, and says why. (A requeue has no limit: Oarbank doesn't count a transient end
    as a failure.)"""


@dataclass
class StepResult:
    exit_code: int | None            # None: timed out
    seconds: float


CHECKOUT_SCRIPT = "set -euo pipefail\n" + GIT_AUTH + r'''
# GitHub: the repository under OARBANK_CI_GIT_BASE. A git source: its own URL (OARBANK_CI_GIT_URL).
url="${OARBANK_CI_GIT_URL:-${OARBANK_CI_GIT_BASE:-https://github.com}/${OARBANK_CI_REPO}.git}"
m="${OARBANK_CI_MIRRORS}/${OARBANK_CI_MIRROR:-$(printf '%s' "$OARBANK_CI_REPO" | tr '/' '_')}.git"
# The GitHub token goes to git through its environment config (not argv, which other accounts can see) and only for
# the git server's URL; it is not written into the checkout.
if [ -n "${OARBANK_CI_GIT_TOKEN:-}" ]; then
  _oc_n="${GIT_CONFIG_COUNT:-0}"
  export "GIT_CONFIG_KEY_${_oc_n}=http.${OARBANK_CI_GIT_BASE:-https://github.com}/.extraheader"
  export "GIT_CONFIG_VALUE_${_oc_n}=AUTHORIZATION: basic $(printf 'x-access-token:%s' "$OARBANK_CI_GIT_TOKEN" | base64 | tr -d '\n')"
  export GIT_CONFIG_COUNT=$((_oc_n + 1))
fi
unset OARBANK_CI_GIT_TOKEN
mkdir -p "$OARBANK_CI_MIRRORS"
oc_lock "$m"
for i in 1 2 3; do
  # Every branch, then the commit itself unless a branch brought it (some servers refuse fetching by commit id).
  if git -C "$m" fetch -q --prune --no-tags "$url" '+refs/heads/*:refs/heads/*' \
     && { git -C "$m" cat-file -e "${OARBANK_CI_SHA}^{commit}" 2>/dev/null \
          || git -C "$m" fetch -q --no-tags "$url" "$OARBANK_CI_SHA"; }; then break; fi
  [ "$i" = 3 ] && exit 75
  sleep $((i * 5))
done
# A fresh folder, made by this account: git refuses one that belongs to another (on the macos lane the runner made it).
# In a container it is a mount point, which cannot be removed: there it is only emptied.
rm -rf "$OARBANK_CI_SRC" 2>/dev/null || find "$OARBANK_CI_SRC" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
git clone -q --no-checkout "$m" "$OARBANK_CI_SRC"
oc_unlock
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

    def _run(self, script: str, env: dict, log: Path, timeout_s: float, stdin: str | None = None) -> StepResult:
        (self.workdir / "home").mkdir(parents=True, exist_ok=True)
        (self.workdir / "tmp").mkdir(parents=True, exist_ok=True)
        start = time.time()
        with open(log, "ab") as out:
            p = subprocess.Popen(["/bin/bash", "-c", script], env={**self.env_base(), **env}, cwd=str(self.workdir),
                                 stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                 stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            if stdin is not None:
                p.stdin.write(stdin.encode())
                p.stdin.close()
            try:
                code = p.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                return StepResult(None, time.time() - start)
        return StepResult(code, time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, log, timeout_s)

    def run(self, script: str, env: dict, log: Path, timeout_s: float, stdin: str | None = None) -> StepResult:
        return self._run(script, env, log, timeout_s, stdin)

    def run_guest(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        """No virtual machine here: the same script and variables, on this machine."""
        dirs = {"OARBANK_WORK": self.workdir, "OARBANK_SCRATCH": self.workdir / "guest-scratch",
                "OARBANK_OUT": self.workdir / "guest-out"}
        for d in dirs.values():
            d.mkdir(exist_ok=True)
        return self._run(script, {**env, **{k: str(v) for k, v in dirs.items()}}, log, timeout_s)

    def cleanup(self):
        tidy(self.workdir)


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
            if e.code == "image_not_approved":
                raise NotGranted("ci/image_not_approved", e.detail) from None
            raise InfraError(f"ci/broker_{e.code}", NETWORK_REFUSALS.get(e.code, e.detail)) from None
        if r.extra.get("timed_out"):
            return StepResult(None, time.time() - start)
        return StepResult(r.exit_code, time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, timeout_s, with_caches=False)

    def run(self, script: str, env: dict, log: Path, timeout_s: float, stdin: str | None = None) -> StepResult:
        return self._run(script, env, timeout_s, with_caches=True)       # linux jobs get no stdin

    def cleanup(self):
        pass


class HostSessionExecutor:
    """Lanes macos and vm: steps run as the node's pooled CI account, in its own launchd user domain, outside the module
    sandbox (Oarbank core 2.12 host sessions, broker verb `host_session.run`).

    The session's cwd is the job's work directory; the account's home is fresh for each attempt and wiped after it.
    The node caches (`data:cache`, `data:mirrors`) are shared into the session, so they persist across jobs."""
    lane = "macos"
    SHARES = ("data:cache", "data:mirrors")
    # Refusals that are about this node, not the job: Oarbank runs the job elsewhere.
    REFUSALS = {
        "host_session_not_granted": "host sessions are not granted to this module on this node (oarbank host-session assign)",
        "host_session_unsupported": "this node cannot run host sessions",
        "host_session_unavailable": "no free host-session slot on this node",
        "network_disabled": "the owner turned open networking off on this node (oarbank open-network resume)",
        "guest_image_missing": f"this node has no macOS guest image named {GUEST_IMAGE}",
        "guest_unavailable": "the macOS guest did not start, or ended before its command did",
    }

    def __init__(self, workdir: Path, data_dir: Path):
        from oarbank_sdk import broker
        if not broker.available():
            raise InfraError("ci/no_host_session", "this node's agent offers no broker")
        self.broker, self.workdir = broker, workdir
        self.shared: dict = {}
        self._cleaned = False
        try:
            st = broker.status().get("host_session") or {}
        except broker.BrokerError as e:
            raise InfraError("ci/no_host_session", e.detail) from None
        if not st.get("available"):
            raise InfraError("ci/no_host_session", "host sessions are not available on this node"
                             + (f": {st['reason']}" if st.get("reason") else ""))

    def _call(self, argv: list[str], env: dict, timeout_s: float, stdin: str | None = None):
        try:
            return self.broker.host_session_run(argv, cwd=".", env=env, timeout_s=timeout_s, stdin=stdin,
                                                share=list(self.SHARES))
        except self.broker.BrokerError as e:
            raise InfraError(f"ci/{e.code}", self.REFUSALS.get(e.code, e.detail)) from None

    def env_base(self) -> dict:
        if not self.shared:
            r = self._call(["/usr/bin/true"], {}, 60)        # shares the caches and learns where they are
            self.shared = r.shared or {}
        cache = self.shared.get("data:cache") or ""
        return {"CI": "true", "OARBANK_CI": "1", "LANG": "en_US.UTF-8",
                "OARBANK_CI_CACHE": cache, "OARBANK_CI_MIRRORS": self.shared.get("data:mirrors") or ""}

    def _run(self, script: str, env: dict, log: Path, timeout_s: float, stdin: str | None = None) -> StepResult:
        start = time.time()
        rel = os.path.relpath(log, self.workdir)
        # The job's temp files live in its work directory: always there, private to the job, and removed with it.
        # (The session's own TMPDIR, under /var/folders, can be missing after the account's previous wipe.)
        wrapped = (f'export OARBANK_CI_SRC="$PWD/src" TMPDIR="$PWD/tmp/"\nmkdir -p "$TMPDIR"\n'
                   f'exec >>{shlex.quote(rel)} 2>&1\n{script}')
        r = self._call(["/bin/bash", "-c", wrapped], {**self.env_base(), **env}, timeout_s, stdin)
        if r.timed_out:
            return StepResult(None, time.time() - start)
        code = r.exit_code if r.exit_code is not None else 128 + (r.signal or 9)
        # What the session printed before its own redirect took over (a shell that cannot open the log, say) never
        # reaches the log: add it, so a failed step always says why.
        early = "".join(x for x in (r.stdout_tail, r.stderr_tail) if x).strip()
        if code != 0 and early:
            try:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"\n[host session output]\n{early}\n")
            except OSError:
                pass
        return StepResult(code, time.time() - start)

    def checkout(self, env: dict, log: Path, timeout_s: float = 900) -> StepResult:
        return self._run(CHECKOUT_SCRIPT, env, log, timeout_s)

    def run(self, script: str, env: dict, log: Path, timeout_s: float, stdin: str | None = None) -> StepResult:
        return self._run(script, env, log, timeout_s, stdin)

    def run_guest(self, script: str, env: dict, log: Path, timeout_s: float) -> StepResult:
        """The job's guest_run: in a fresh macOS virtual machine with a logged-in desktop (core 2.14), which has a copy
        of the work directory and none of the node's caches. Its files don't come back, so its output is streamed into
        the log here, as it arrives."""
        start = time.time()
        # DEVELOPER_DIR names the node's Xcode; the guest has its own, already selected.
        genv = {"CI": "true", "OARBANK_CI": "1", "LANG": "en_US.UTF-8",
                **{k: v for k, v in env.items() if k != "DEVELOPER_DIR"}}
        wrapped = f'exec 2>&1\nexport OARBANK_CI_SRC="$OARBANK_WORK/src"\n{script}'
        with open(log, "a", encoding="utf-8") as f:
            def write(_stream, text):
                f.write(text)
                f.flush()

            f.write(f"\n::: macOS guest ({GUEST_IMAGE})\n")
            f.flush()
            try:
                r = self.broker.host_session_run(["/bin/bash", "-c", wrapped], env=genv, timeout_s=timeout_s,
                                                 guest=GUEST_IMAGE, on_output=write)
            except self.broker.BrokerError as e:
                if e.code == "guest_not_granted":
                    raise NotGranted(f"ci/{e.code}", "this job was planned for a stage that may not start a macOS "
                                     "virtual machine; the module version that plans the jobs may be older than the "
                                     "one that runs them (oarbank module show ci)") from None
                raise InfraError(f"ci/{e.code}", self.REFUSALS.get(e.code, e.detail)) from None
            g = r.guest or {}
            f.write(f"\n::: guest: macOS {g.get('macos', '?')}, Xcode {g.get('xcode', '?')}, build {g.get('build', '?')}\n")
        if r.timed_out:
            return StepResult(None, time.time() - start)
        return StepResult(r.exit_code if r.exit_code is not None else 128 + (r.signal or 9), time.time() - start)

    def cleanup(self):
        """Run as the account before the lease ends: remove what the job left in the work directory and outside the
        home (temp files, simulators). The helper then kills the account's processes and wipes its home; doing the
        bulk here keeps that wipe small and leaves nothing behind for a later job, whatever the job did."""
        if self._cleaned:
            return
        self._cleaned = True
        try:
            self.broker.host_session_run(["/bin/bash", "-c", SESSION_CLEANUP], cwd=".", env={}, timeout_s=180,
                                         share=list(self.SHARES))
        except Exception:                                    # noqa: BLE001 (best effort: the helper's wipe follows)
            pass


def tidy(workdir: Path):
    """What a job leaves in its work directory, except the log: the checkout, temp files, the home of a local run."""
    import shutil
    for name in ("src", "tmp", "home", "job.sh", "guest-out", "guest-scratch"):
        p = workdir / name
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists() or p.is_symlink():
                p.unlink()
        except OSError:
            pass


# The account's own pass at the end of every macos/vm job (best effort; never fails the job). The work directory keeps
# only logs/. Temp files the account made anywhere it can write, its simulators, and its VM clones go too.
SESSION_CLEANUP = r'''
rm -rf ./src ./tmp ./job.sh 2>/dev/null
me="$(id -u)"
# (the two overrides exist for the tests, which must not touch the developer's own files)
for d in ${OARBANK_CI_SHARED_TMP-/private/tmp /private/var/tmp}; do
  find "$d" -mindepth 1 -maxdepth 1 -user "$me" -exec rm -rf {} + 2>/dev/null
done
for d in "${TMPDIR:-}" "${OARBANK_CI_USER_CACHE-$(getconf DARWIN_USER_CACHE_DIR 2>/dev/null)}"; do
  [ -n "$d" ] && [ -d "$d" ] && find "$d" -mindepth 1 -maxdepth 1 ! -name 'com.apple.*' ! -name TemporaryItems -exec rm -rf {} + 2>/dev/null
  # TemporaryItems stays (macOS recreates it), but not what Xcode's tools leave in it (NSIRD_* folders): the
  # account made them and may remove them, while the helper's root wipe is refused even a listing of the folder.
  [ -n "$d" ] && [ -d "$d/TemporaryItems" ] && find "$d/TemporaryItems" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null
done
if command -v xcrun >/dev/null 2>&1; then
  xcrun simctl shutdown all >/dev/null 2>&1
  xcrun simctl list devices -j 2>/dev/null | /usr/bin/python3 -c '
import json,sys,subprocess
for rt in json.load(sys.stdin).get("devices",{}).values():
    for d in rt:
        if d["name"].startswith("oarci-"):
            subprocess.run(["xcrun","simctl","delete",d["udid"]],capture_output=True)
' 2>/dev/null
fi
rm -rf "$HOME/Library/Developer/Xcode/DerivedData" "$HOME/Library/Developer/CoreSimulator/Caches" 2>/dev/null
find "$HOME/Library/Caches" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null
exit 0
'''


SIMULATOR_SETUP = r'''
if [ -n "${OARBANK_CI_SIMULATOR_TYPE:-}" ]; then
  _dt="$(xcrun simctl list devicetypes -j | /usr/bin/python3 -c 'import json,sys,os; w=os.environ["OARBANK_CI_SIMULATOR_TYPE"]; d=[x for x in json.load(sys.stdin)["devicetypes"] if x["name"]==w]; print(d[0]["identifier"] if d else "")')"
  [ -n "$_dt" ] || { echo "simulator type '$OARBANK_CI_SIMULATOR_TYPE' is not available on this node"; exit 2; }
  # the newest iOS runtime that has this device type: some runtimes are for a single device
  _rt="$(xcrun simctl list runtimes -j | /usr/bin/python3 -c 'import json,sys
r=[x for x in json.load(sys.stdin)["runtimes"] if x.get("isAvailable") and x.get("platform","")=="iOS"]
if not r: sys.exit()
r=[x for x in r if "supportedDeviceTypes" not in x or any(d.get("identifier")==sys.argv[1] for d in x["supportedDeviceTypes"])]
print(max(r,key=lambda x:[int(p) for p in x["version"].split(".")])["identifier"] if r else "none")' "$_dt")"
  [ -n "$_rt" ] || { echo "no iOS simulator runtime on this node"; exit 75; }
  [ "$_rt" != none ] || { echo "no iOS simulator runtime here supports '$OARBANK_CI_SIMULATOR_TYPE'"; exit 2; }
  OARBANK_CI_SIMULATOR_ID="$(xcrun simctl create "oarci-${OARBANK_CI_JOB_ID}" "$_dt" "$_rt")" || { echo "could not create the simulator '$OARBANK_CI_SIMULATOR_TYPE' ($_rt)"; exit 2; }
  export OARBANK_CI_SIMULATOR_ID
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
cleanup() { rm -f "${OARBANK_CI_VM_KEY:-}"; lume stop "$name" ${st[@]+"${st[@]}"} >/dev/null 2>&1 || true; lume delete "$name" --force ${st[@]+"${st[@]}"} >/dev/null 2>&1 || true; }
trap cleanup EXIT
lume run "$name" --no-display ${st[@]+"${st[@]}"} >/dev/null 2>&1 &
for i in $(seq 1 120); do ip="$(lume get "$name" -f json ${st[@]+"${st[@]}"} 2>/dev/null | /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); d=d[0] if isinstance(d,list) else d; print(d.get("ipAddress") or "")' 2>/dev/null || true)"; [ -n "$ip" ] && nc -z "$ip" 22 2>/dev/null && break; sleep 2; done
[ -n "${ip:-}" ] || { echo "the VM did not come up"; exit 75; }
OARBANK_CI_VM_KEY="$(mktemp)"; chmod 600 "$OARBANK_CI_VM_KEY"; cat > "$OARBANK_CI_VM_KEY"   # the key arrives on stdin
ssh_opts=(-i "$OARBANK_CI_VM_KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes)
rsync -a -e "ssh ${ssh_opts[*]}" "$OARBANK_CI_SRC/" "$OARBANK_CI_VM_USER@$ip:src/"
ssh "${ssh_opts[@]}" "$OARBANK_CI_VM_USER@$ip" "cd src && OARBANK_CI_SRC=\$HOME/src bash -s" < "$OARBANK_CI_VM_SCRIPT"
'''
