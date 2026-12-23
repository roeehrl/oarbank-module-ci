"""The repo file `.oarbank/ci.toml`: which jobs a commit runs, where and how.

    version = 1
    branches = ["main"]               # pushes to these branches run CI (open pull requests always do)
    profiles = ["rust"]               # shared setup from the module's profiles (built in, or the owner's settings)
    env = { CARGO_TERM_COLOR = "always" }

    [[job]]
    name = "test"                     # the check's name on GitHub
    lane = "linux"                    # linux (a fresh container), macos (a host session), vm (a throwaway macOS VM)
    run = "cargo test --locked"
    timeout = "40m"

The parser is strict: an unknown key or a bad value is an error with its path, and a commit whose file is invalid
gets one failing check, `ci/config`, that says what is wrong. It never guesses.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

PATH = ".oarbank/ci.toml"
LANES = ("linux", "macos", "vm")
EVENTS = ("pull_request", "push", "schedule", "manual")
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
RESERVED_ENV = re.compile(r"^(OARBANK_|GITHUB_TOKEN$|OARBANK_CI_TOKEN$|PATH$|HOME$)")
DURATION = re.compile(r"^(\d+)(s|m|h)?$")
MAX_JOBS = 64
DEFAULT_TIMEOUT_S = 3600
MAX_TIMEOUT_S = 6 * 3600
QUIET_MAX_TIMEOUT_S = 25 * 60       # the quiet stages allow 30 min, checkout included
GUEST_MAX_TIMEOUT_S = 110 * 60      # the guest stages allow 2 h, checkout included


class ConfigError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Job:
    name: str
    lane: str
    run: str
    timeout_s: int = DEFAULT_TIMEOUT_S
    on: tuple[str, ...] = ("pull_request", "push", "manual")
    schedule: str | None = None
    profiles: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    image: str | None = None          # linux: a profile image name, overriding the profiles'
    xcode: str | None = None          # macos/vm: a version constraint, e.g. "27.2" or ">=27, <28"
    simulator: str | None = None      # macos: a device type for a fresh per-job simulator
    quiet: bool = False               # real-time deadlines: run alone on its node, at full speed
    guest_run: str | None = None      # macos: a second command, after `run`, in a fresh macOS VM with a desktop
    submodules: bool = True
    cpu: float | None = None
    mem_gb: float | None = None

    def compact(self) -> list:
        """The few fields the coordinator needs to place the job (reports are at most 4 KiB)."""
        return [self.name, self.lane, self.timeout_s, self.mode, self.cpu or 0, self.mem_gb or 0]

    @property
    def mode(self) -> int:
        """Which of its lane's stages the job runs on: 0 the plain one, 1 quiet, 2 with a macOS guest."""
        return 2 if self.guest_run else int(self.quiet)


@dataclass(frozen=True)
class Config:
    version: int
    branches: tuple[str, ...]
    pull_requests: bool
    profiles: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    jobs: tuple[Job, ...] = field(default_factory=tuple)

    def jobs_for(self, event: str) -> list[Job]:
        return [j for j in self.jobs if event in j.on]


def _duration(v, path: str, problems: list[str]) -> int | None:
    if isinstance(v, int) and not isinstance(v, bool):
        secs = v
    elif isinstance(v, str) and DURATION.match(v.strip()):
        n, unit = DURATION.match(v.strip()).groups()
        secs = int(n) * {"s": 1, "m": 60, "h": 3600, None: 1}[unit]
    else:
        problems.append(f"{path}: a duration such as 90, \"45m\" or \"2h\"")
        return None
    if not 1 <= secs <= MAX_TIMEOUT_S:
        problems.append(f"{path}: between 1 s and {MAX_TIMEOUT_S // 3600} h")
        return None
    return secs


def _str_list(v, path: str, problems: list[str], pattern: re.Pattern | None = None) -> tuple[str, ...]:
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        problems.append(f"{path}: a list of non-empty strings")
        return ()
    if pattern:
        for x in v:
            if not pattern.match(x):
                problems.append(f"{path}: {x!r} is not a valid name")
    return tuple(v)


def _env(v, path: str, problems: list[str]) -> tuple[tuple[str, str], ...]:
    if not isinstance(v, dict):
        problems.append(f"{path}: a table of NAME = \"value\"")
        return ()
    out = []
    for k, val in v.items():
        if not ENV_NAME.match(k) or RESERVED_ENV.match(k):
            problems.append(f"{path}.{k}: not an allowed variable name")
        elif not isinstance(val, (str, int, float, bool)):
            problems.append(f"{path}.{k}: a string or number")
        else:
            out.append((k, str(val).lower() if isinstance(val, bool) else str(val)))
    return tuple(sorted(out))


def _check_keys(table: dict, allowed: set[str], path: str, problems: list[str]):
    for k in table:
        if k not in allowed:
            problems.append(f"{path}{k}: unknown key")


JOB_KEYS = {"name", "lane", "run", "timeout", "on", "schedule", "profiles", "env", "image", "xcode", "simulator",
            "quiet", "submodules", "cpu", "mem_gb", "guest_run"}
TOP_KEYS = {"version", "branches", "pull_requests", "profiles", "env", "job"}


def parse(text: str) -> Config:
    from . import cron

    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError([f"{PATH}: not valid TOML: {e}"]) from None
    problems: list[str] = []
    _check_keys(doc, TOP_KEYS, "", problems)
    version = doc.get("version")
    if version != 1:
        problems.append("version: must be 1")
    branches = _str_list(doc.get("branches", []), "branches", problems)
    pull_requests = doc.get("pull_requests", True)
    if not isinstance(pull_requests, bool):
        problems.append("pull_requests: true or false")
    profiles = _str_list(doc.get("profiles", []), "profiles", problems, NAME)
    env = _env(doc.get("env", {}), "env", problems)
    raw_jobs = doc.get("job", [])
    if not isinstance(raw_jobs, list) or not raw_jobs:
        problems.append("job: at least one [[job]]")
        raw_jobs = []
    if len(raw_jobs) > MAX_JOBS:
        problems.append(f"job: at most {MAX_JOBS} jobs")
    jobs, seen = [], set()
    for i, j in enumerate(raw_jobs):
        p = f"job[{i}]."
        if not isinstance(j, dict):
            problems.append(f"job[{i}]: a table")
            continue
        _check_keys(j, JOB_KEYS, p, problems)
        name = j.get("name")
        if not isinstance(name, str) or not NAME.match(name):
            problems.append(f"{p}name: lowercase letters, digits, '.', '_' or '-', at most 64")
            name = f"job{i}"
        elif name in seen or name == "config":
            problems.append(f"{p}name: {name!r} is used twice or reserved")
        seen.add(name)
        lane = j.get("lane")
        if lane not in LANES:
            problems.append(f"{p}lane: one of {', '.join(LANES)}")
        run = j.get("run")
        if not isinstance(run, str) or not run.strip():
            problems.append(f"{p}run: a shell command")
            run = ""
        timeout = _duration(j.get("timeout", DEFAULT_TIMEOUT_S), f"{p}timeout", problems) or DEFAULT_TIMEOUT_S
        schedule = j.get("schedule")
        default_on = ["schedule"] if schedule else ["pull_request", "push", "manual"]
        on = _str_list(j.get("on", default_on), f"{p}on", problems)
        for ev in on:
            if ev not in EVENTS:
                problems.append(f"{p}on: {ev!r} is not one of {', '.join(EVENTS)}")
        if schedule is not None:
            if not isinstance(schedule, str):
                problems.append(f"{p}schedule: a cron expression")
            else:
                try:
                    cron.parse(schedule)
                except ValueError as e:
                    problems.append(f"{p}schedule: {e}")
            if "schedule" not in on:
                problems.append(f"{p}on: a job with a schedule lists \"schedule\"")
        elif "schedule" in on:
            problems.append(f"{p}schedule: required when on includes \"schedule\"")
        quiet = j.get("quiet", False)
        submodules = j.get("submodules", True)
        for key, val in (("quiet", quiet), ("submodules", submodules)):
            if not isinstance(val, bool):
                problems.append(f"{p}{key}: true or false")
        if quiet is True and lane == "vm":
            problems.append(f"{p}quiet: only for lanes \"linux\" and \"macos\"")
        if quiet is True and timeout > QUIET_MAX_TIMEOUT_S:
            problems.append(f"{p}timeout: a quiet job runs at most {QUIET_MAX_TIMEOUT_S // 60} minutes")
        guest_run = j.get("guest_run")
        if guest_run is not None:
            if not isinstance(guest_run, str) or not guest_run.strip():
                problems.append(f"{p}guest_run: a shell command")
                guest_run = None
            if lane != "macos":
                problems.append(f"{p}guest_run: only for lane \"macos\"")
            if quiet is True:
                problems.append(f"{p}guest_run: not with quiet (a guest job always runs at full speed)")
            if timeout > GUEST_MAX_TIMEOUT_S:
                problems.append(f"{p}timeout: a job with guest_run runs at most {GUEST_MAX_TIMEOUT_S // 60} minutes")
        strs = {}
        for key in ("image", "xcode", "simulator"):
            val = j.get(key)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                problems.append(f"{p}{key}: a non-empty string")
            strs[key] = val
        if strs["image"] and lane != "linux":
            problems.append(f"{p}image: only for lane \"linux\"")
        if (strs["xcode"] or strs["simulator"]) and lane == "linux":
            problems.append(f"{p}xcode/simulator: only for lanes \"macos\" and \"vm\"")
        nums = {}
        for key, lo, hi in (("cpu", 0.5, 64), ("mem_gb", 0.25, 256)):
            val = j.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or not lo <= val <= hi):
                problems.append(f"{p}{key}: a number from {lo} to {hi}")
                val = None
            nums[key] = float(val) if val is not None else None
        jobs.append(Job(name=name, lane=lane if lane in LANES else "linux", run=run, timeout_s=timeout, on=tuple(on),
                        schedule=schedule if isinstance(schedule, str) else None,
                        profiles=_str_list(j.get("profiles", []), f"{p}profiles", problems, NAME),
                        env=_env(j.get("env", {}), f"{p}env", problems), image=strs["image"], xcode=strs["xcode"],
                        simulator=strs["simulator"], quiet=quiet is True, submodules=submodules is not False,
                        cpu=nums["cpu"], mem_gb=nums["mem_gb"], guest_run=guest_run))
    if problems:
        raise ConfigError(problems)
    return Config(version=1, branches=branches, pull_requests=pull_requests, profiles=profiles, env=env,
                  jobs=tuple(jobs))
