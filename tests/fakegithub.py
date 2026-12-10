"""An in-memory GitHub REST API for tests: enough of repos, pulls, branches, contents, comments, collaborators and
check runs to drive the watcher and the runner's reporter. It plugs into `github.Http` as its `opener`."""
from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.parse
from email.message import Message


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = json.dumps(body).encode() if body is not None else b""
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self):
        return self._body


class FakeGitHub:
    def __init__(self):
        self.repos: dict[str, dict] = {}          # full -> {private, default_branch, branches{name: sha}, files{sha: {path: text}}, pulls[], comments[]}
        self.check_runs: dict[int, dict] = {}
        self.next_id = 1000
        self.perms: dict[tuple, str] = {}        # (full, user) -> role
        self.calls: list[tuple] = []
        self.app_id = "42"

    # ---- setup helpers -----------------------------------------------------------------------------------------
    def add_repo(self, full, private=True, default="main"):
        self.repos[full] = {"private": private, "default_branch": default, "branches": {}, "files": {}, "pulls": [],
                            "comments": []}

    def commit(self, full, sha, files: dict, branch: str | None = None):
        self.repos[full]["files"][sha] = files
        if branch:
            self.repos[full]["branches"][branch] = sha

    def open_pr(self, full, number, sha, ref="feature", head_repo=None, assoc="OWNER"):
        self.repos[full]["pulls"] = [p for p in self.repos[full]["pulls"] if p["number"] != number]
        self.repos[full]["pulls"].append({"number": number, "state": "open", "author_association": assoc,
                                          "head": {"sha": sha, "ref": ref,
                                                   "repo": {"full_name": head_repo or full}}})

    def runs_for(self, full, sha):
        return [r for r in self.check_runs.values() if r["repo"] == full and r["head_sha"] == sha]

    # ---- the opener -----------------------------------------------------------------------------------------------
    def open(self, req, timeout=None):
        url = urllib.parse.urlparse(req.full_url)
        q = dict(urllib.parse.parse_qsl(url.query))
        body = json.loads(req.data) if req.data else None
        self.calls.append((req.get_method(), url.path, q, body))
        status, data = self.route(req.get_method(), url.path, q, body)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", Message(), io.BytesIO(json.dumps(
                {"message": str(data)}).encode()))
        return _Resp(status, data)

    def route(self, method, path, q, body):
        page = int(q.get("page", 1))
        m = re.fullmatch
        if path == "/app/installations":
            return 200, [{"id": 7}] if page == 1 else []
        if m(r"/app/installations/\d+/access_tokens", path):
            return 201, {"token": f"ghs_test_{len(self.calls)}", "expires_at": "2099-01-01T00:00:00Z"}
        if path == "/installation/repositories":
            items = [{"full_name": f, "private": r["private"], "default_branch": r["default_branch"]}
                     for f, r in self.repos.items()]
            return 200, {"repositories": items if page == 1 else []}
        g = m(r"/repos/([^/]+/[^/]+)/(.*)", path)
        if not g:
            return 404, "no route"
        full, rest = g.group(1), g.group(2)
        repo = self.repos.get(full)
        if repo is None:
            return 404, "no repo"
        if rest == "installation":
            return 200, {"id": 7}
        b = m(r"branches/(.+)", rest)
        if b and method == "GET":
            name = urllib.parse.unquote(b.group(1))
            if name not in repo["branches"]:
                return 404, "no branch"
            return 200, {"name": name, "commit": {"sha": repo["branches"][name]}}
        if rest == "branches":
            return 200, [{"name": n} for n in repo["branches"]] if page == 1 else []
        if rest == "pulls":
            return 200, [p for p in repo["pulls"] if p["state"] == "open"] if page == 1 else []
        pr = m(r"pulls/(\d+)", rest)
        if pr:
            for p in repo["pulls"]:
                if p["number"] == int(pr.group(1)):
                    return 200, p
            return 404, "no pr"
        c = m(r"contents/(.+)", rest)
        if c:
            files = repo["files"].get(q.get("ref"), {})
            path_ = urllib.parse.unquote(c.group(1))
            if path_ not in files:
                return 404, "no file"
            return 200, {"type": "file", "content": base64.b64encode(files[path_].encode()).decode()}
        if rest == "issues/comments":
            since = q.get("since", "")
            items = [x for x in repo["comments"] if x["created_at"] >= since]
            return 200, items if page == 1 else []
        perm = m(r"collaborators/([^/]+)/permission", rest)
        if perm:
            role = self.perms.get((full, perm.group(1)), "none")
            if role == "none":
                return 404, "not a collaborator"
            return 200, {"role_name": role}
        cr = m(r"commits/([0-9a-f]+)/check-runs", rest)
        if cr:
            runs = [r for r in self.runs_for(full, cr.group(1)) if not q.get("app_id") or q["app_id"] == self.app_id]
            return 200, {"check_runs": runs if page == 1 else [], "total_count": len(runs)}
        if rest == "check-runs" and method == "POST":
            self.next_id += 1
            run = {"id": self.next_id, "repo": full, **body}
            self.check_runs[self.next_id] = run
            return 201, run
        one = m(r"check-runs/(\d+)", rest)
        if one:
            run = self.check_runs.get(int(one.group(1)))
            if not run:
                return 404, "no run"
            if method == "PATCH":
                run.update(body)
            return 200, run
        return 404, f"no route {rest}"
