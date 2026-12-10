"""Five-field cron expressions (minute hour day-of-month month day-of-week), evaluated in UTC.

Supports `*`, numbers, ranges `a-b`, steps `*/n` and `a-b/n`, lists, and day names (`mon`) and month names (`jan`).
As in classic cron, when both day fields are restricted a day matches if either does.
"""
from __future__ import annotations

import datetime as dt

FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
NAMES = {
    3: {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())},
    4: {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())},
}


def _value(tok: str, idx: int) -> int:
    t = tok.lower()
    if t in NAMES.get(idx, {}):
        return NAMES[idx][t]
    if not t.isdigit():
        raise ValueError(f"{tok!r} is not a number")
    return int(t)


def _field(text: str, idx: int) -> frozenset[int]:
    name, lo, hi = FIELDS[idx]
    out: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise ValueError(f"bad step in {name}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            a, b = _value(x, idx), _value(y, idx)
        else:
            a = _value(part, idx)
            b = hi if step > 1 else a
        if not (lo <= a <= hi and lo <= b <= hi and a <= b):
            raise ValueError(f"{name} out of range {lo}-{hi}")
        out.update(range(a, b + 1, step))
    if idx == 4 and 7 in out:
        out.discard(7)
        out.add(0)
    return frozenset(out)


def parse(expr: str) -> tuple:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("five fields: minute hour day month weekday")
    sets = tuple(_field(p, i) for i, p in enumerate(parts))
    return sets + (parts[2] != "*", parts[4] != "*")


def matches(expr, when: dt.datetime) -> bool:
    """expr: a cron string, or what parse() returned."""
    minute, hour, day, month, weekday, day_restricted, wd_restricted = parse(expr) if isinstance(expr, str) else expr
    if when.minute not in minute or when.hour not in hour or when.month not in month:
        return False
    d_ok, w_ok = when.day in day, (when.isoweekday() % 7) in weekday
    if day_restricted and wd_restricted:
        return d_ok or w_ok
    return d_ok and w_ok


def due(expr: str, last_run: float | None, now: float) -> float | None:
    """The latest minute in (last_run, now] that matches, as a UTC timestamp, or None. A first look (last_run None)
    only fires for the current minute, so enabling a schedule never replays a backlog."""
    end = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(second=0, microsecond=0)
    start = end if last_run is None else dt.datetime.fromtimestamp(last_run, dt.timezone.utc).replace(
        second=0, microsecond=0) + dt.timedelta(minutes=1)
    if (end - start) > dt.timedelta(days=8):
        start = end - dt.timedelta(days=8)
    parsed, t = parse(expr), end
    while t >= start:
        if matches(parsed, t):
            return t.timestamp()
        t -= dt.timedelta(minutes=1)
    return None
