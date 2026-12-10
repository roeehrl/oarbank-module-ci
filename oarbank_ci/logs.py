"""Job logs: secret redaction, the tail GitHub shows, and annotations from compiler and test output."""
from __future__ import annotations

import re

SUMMARY_MAX = 60000        # GitHub's limit for a check run's output.summary/text is 65535 characters
ANNOTATIONS_MAX = 50       # per request
TAIL_LINES = 150

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# path:line:col: error: message   (clang, swiftc, gcc, go, tsc --pretty false)
CLANG = re.compile(r"^(?P<path>[^\s:][^:]*?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*(?P<level>error|warning):\s*(?P<msg>.+)$")
# rustc: "error[E0308]: mismatched types" then "  --> src/main.rs:4:5"
RUST_HEAD = re.compile(r"^(?P<level>error|warning)(?:\[(?P<code>[A-Z]\d+)\])?: (?P<msg>.+)$")
RUST_LOC = re.compile(r"^\s*--> (?P<path>[^:]+):(?P<line>\d+):(?P<col>\d+)")
# Kotlin/Gradle: "e: file:///w/src/app/Main.kt:12:5 Unresolved reference"
KOTLIN = re.compile(r"^(?P<level>[ew]): (?:file://)?(?P<path>[^:]+):(?P<line>\d+):(?P<col>\d+) (?P<msg>.+)$")
# XCTest: "/path/File.swift:42: error: -[Suite test] : XCTAssertEqual failed"
XCTEST = re.compile(r"^(?P<path>/[^:]+):(?P<line>\d+): error: (?P<msg>.+)$")


class Redactor:
    def __init__(self, secrets: list[str]):
        self.secrets = sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "***")
        return text


def clean(text: str) -> str:
    return ANSI.sub("", text).replace("\r\n", "\n")


def tail(text: str, lines: int = TAIL_LINES, limit: int = SUMMARY_MAX - 2000) -> str:
    out = "\n".join(clean(text).splitlines()[-lines:])
    if len(out) > limit:
        out = out[-limit:]
    return out


def _relative(path: str, roots: list[str]) -> str | None:
    p = path.strip()
    for r in roots:
        r = r.rstrip("/") + "/"
        if p.startswith(r):
            return p[len(r):]
    if p.startswith("/"):
        return None                      # outside the checkout: GitHub can't place it
    return p.lstrip("./")


def annotations(text: str, roots: list[str], limit: int = ANNOTATIONS_MAX) -> list[dict]:
    """GitHub check annotations from a log, errors first, de-duplicated. Paths are made relative to the checkout
    (`roots` are its absolute paths on the node and in the container); others are dropped."""
    found: list[dict] = []
    seen = set()
    pending_rust = None
    for raw in clean(text).splitlines():
        line = raw.rstrip()
        m = RUST_HEAD.match(line)
        if m:
            pending_rust = m
            continue
        loc = RUST_LOC.match(line)
        if loc and pending_rust:
            path = _relative(loc["path"], roots)
            if path:
                found.append({"path": path, "line": int(loc["line"]), "level": pending_rust["level"],
                              "msg": pending_rust["msg"]})
            pending_rust = None
            continue
        for rx in (XCTEST, CLANG, KOTLIN):
            m = rx.match(line)
            if m:
                path = _relative(m["path"], roots)
                if path:
                    level = m["level"] if "level" in rx.groupindex else "error"
                    level = {"e": "error", "w": "warning"}.get(level, level)
                    found.append({"path": path, "line": int(m["line"]), "level": level, "msg": m["msg"]})
                break
    out = []
    for f in sorted(found, key=lambda f: f["level"] != "error"):
        k = (f["path"], f["line"], f["msg"])
        if k in seen:
            continue
        seen.add(k)
        out.append({"path": f["path"], "start_line": f["line"], "end_line": f["line"],
                    "annotation_level": "failure" if f["level"] == "error" else "warning",
                    "message": f["msg"][:1000]})
        if len(out) >= limit:
            break
    return out
