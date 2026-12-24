"""A small GitHub REST client for a GitHub App, standard library only.

It covers what the CI module needs: App and installation tokens, repositories, pull requests, branch heads, file
contents, issue comments, collaborator permissions, and check runs. Requests go through `urllib`, which honours the
agent's egress proxy variables (HTTPS_PROXY). GET answers are cached by ETag: GitHub doesn't count a 304 against the
rate limit, so polling an unchanged repo is nearly free.
"""
from __future__ import annotations

import base64
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import rsa

API = "https://api.github.com"
USER_AGENT = "oarbank-ci"
TIMEOUT_S = 30
CONNECT_TIMEOUTS_S = (4, 4, 8, 14)     # one try each; 30 s in all
DEFAULT_OPENER = None     # tests swap in a fake API


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str, retry_after: float | None = None):
        super().__init__(f"GitHub {status}: {message}")
        self.status, self.message, self.retry_after = status, message, retry_after

    @property
    def transient(self) -> bool:
        return self.status in (0, 429, 500, 502, 503, 504) or (self.status == 403 and self.retry_after is not None)


class _Connection(http.client.HTTPSConnection):
    """Tries to connect more than once. Some networks lose a few percent of new connections, and one poll opens a
    dozen. Nothing of the request has been sent yet, so this is safe for every method."""

    def connect(self):
        for i, t in enumerate(CONNECT_TIMEOUTS_S):
            self.timeout = t
            try:
                super().connect()                       # with a proxy: the tunnel and TLS too
                self.sock.settimeout(TIMEOUT_S)
                return
            except (TimeoutError, ConnectionError):
                sock, self.sock = self.sock, None       # not close(): that also forgets the request being sent
                if sock:
                    sock.close()
                if i == len(CONNECT_TIMEOUTS_S) - 1:
                    raise
                time.sleep(0.2 * i)


class _Https(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_Connection, req, context=self._context)


@dataclass
class Response:
    status: int
    data: object
    headers: dict
    cached: bool = False


Opener = object  # anything with .open(request, timeout=) -> response, for tests


@dataclass
class Http:
    """One authenticated connection to the API. `token` is an installation token or an App JWT (bearer)."""
    token: str
    api: str = API
    opener: Opener | None = None
    etags: dict = field(default_factory=dict)     # url -> (etag, data)
    last_rate: dict = field(default_factory=dict)

    def url(self, path: str, query: dict | None = None) -> str:
        u = path if path.startswith("https://") else self.api.rstrip("/") + path
        if query:
            u += ("&" if "?" in u else "?") + urllib.parse.urlencode(query)
        return u

    def request(self, method: str, path: str, body=None, query: dict | None = None, accept: str | None = None) -> Response:
        url = self.url(path, query)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": accept or "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        cached = self.etags.get(url) if method == "GET" else None
        if cached:
            headers["If-None-Match"] = cached[0]
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        opener = self.opener or DEFAULT_OPENER or urllib.request.build_opener(_Https())
        try:
            resp = opener.open(req, timeout=TIMEOUT_S)
            status, raw, hdrs = resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            status, raw, hdrs = e.code, e.read() or b"", {k.lower(): v for k, v in (e.headers or {}).items()}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise GitHubError(0, f"network: {e}") from None
        self.last_rate = {k: hdrs[k] for k in ("x-ratelimit-remaining", "x-ratelimit-reset") if k in hdrs}
        if status == 304 and cached:
            return Response(200, cached[1], hdrs, cached=True)
        payload = None
        if raw:
            ctype = hdrs.get("content-type", "")
            payload = json.loads(raw) if "json" in ctype else raw
        if status >= 400:
            msg = payload.get("message", "") if isinstance(payload, dict) else str(payload)[:200]
            retry_after = None
            if "retry-after" in hdrs:
                retry_after = float(hdrs["retry-after"])
            elif hdrs.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in hdrs:
                retry_after = max(1.0, float(hdrs["x-ratelimit-reset"]) - time.time())
            raise GitHubError(status, msg, retry_after)
        if method == "GET" and "etag" in hdrs:
            self.etags[url] = (hdrs["etag"], payload)
        return Response(status, payload, hdrs)

    def get(self, path: str, **query) -> object:
        return self.request("GET", path, query=query or None).data

    def paginate(self, path: str, key: str | None = None, per_page: int = 100, limit: int = 1000, **query) -> list:
        out, page = [], 1
        while len(out) < limit:
            data = self.request("GET", path, query={**query, "per_page": per_page, "page": page}).data
            items = data.get(key, []) if key else data
            out.extend(items)
            if len(items) < per_page:
                break
            page += 1
        return out[:limit]


class App:
    """A GitHub App: signs JWTs and mints installation tokens (cached until five minutes before they expire)."""

    def __init__(self, app_id: str | int, private_key_pem: str, api: str = API, opener: Opener | None = None):
        self.app_id = str(app_id)
        self.key = rsa.load_pem(private_key_pem)
        self.api, self.opener = api, opener
        self._tokens: dict = {}

    def jwt(self, now: float | None = None) -> str:
        now = int(now if now is not None else time.time())
        return rsa.jwt_rs256(self.key, {"iat": now - 60, "exp": now + 540, "iss": self.app_id})

    def http(self) -> Http:
        return Http(self.jwt(), self.api, self.opener)

    def installations(self) -> list[dict]:
        return self.http().paginate("/app/installations")

    def installation_for(self, owner: str, repo: str) -> int:
        return int(self.http().get(f"/repos/{owner}/{repo}/installation")["id"])

    def token(self, installation_id: int, repositories: list[str] | None = None,
              permissions: dict | None = None) -> str:
        """An installation token, optionally narrowed to some repositories (names, not owner/name) and permissions."""
        cache_key = (installation_id, tuple(sorted(repositories or [])), tuple(sorted((permissions or {}).items())))
        hit = self._tokens.get(cache_key)
        if hit and hit[1] - time.time() > 300:
            return hit[0]
        body = {}
        if repositories:
            body["repositories"] = sorted(repositories)
        if permissions:
            body["permissions"] = permissions
        r = self.http().request("POST", f"/app/installations/{installation_id}/access_tokens", body=body or {})
        tok = r.data["token"]
        exp = _parse_time(r.data.get("expires_at")) or time.time() + 3600
        self._tokens[cache_key] = (tok, exp)
        return tok


def _parse_time(s: str | None) -> float | None:
    if not s:
        return None
    import datetime as dt
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ---- repository reads -------------------------------------------------------------------------------------------

def installation_repos(http: Http) -> list[dict]:
    return http.paginate("/installation/repositories", key="repositories")


def open_pulls(http: Http, full_name: str) -> list[dict]:
    return http.paginate(f"/repos/{full_name}/pulls", state="open", sort="updated", direction="desc", limit=300)


def branch_head(http: Http, full_name: str, branch: str) -> str | None:
    try:
        data = http.get(f"/repos/{full_name}/branches/{urllib.parse.quote(branch, safe='')}")
    except GitHubError as e:
        if e.status == 404:
            return None
        raise
    return data["commit"]["sha"]


def read_file(http: Http, full_name: str, path: str, ref: str) -> str | None:
    """A text file at a commit, or None when the commit doesn't have it."""
    try:
        data = http.get(f"/repos/{full_name}/contents/{urllib.parse.quote(path)}", ref=ref)
    except GitHubError as e:
        if e.status == 404:
            return None
        raise
    if not isinstance(data, dict) or data.get("type") != "file":
        return None
    return base64.b64decode(data.get("content", "")).decode("utf-8")


def comments_since(http: Http, full_name: str, since_iso: str) -> list[dict]:
    return http.paginate(f"/repos/{full_name}/issues/comments", since=since_iso, sort="created", direction="asc", limit=300)


def permission(http: Http, full_name: str, user: str) -> str:
    """'admin', 'maintain', 'write', 'triage', 'read' or 'none'."""
    try:
        data = http.get(f"/repos/{full_name}/collaborators/{urllib.parse.quote(user)}/permission")
    except GitHubError as e:
        if e.status == 404:
            return "none"
        raise
    return data.get("role_name") or data.get("permission") or "none"


# ---- check runs ---------------------------------------------------------------------------------------------------

def create_check_run(http: Http, full_name: str, **fields) -> dict:
    return http.request("POST", f"/repos/{full_name}/check-runs", body=fields).data


def update_check_run(http: Http, full_name: str, check_run_id: int, **fields) -> dict:
    return http.request("PATCH", f"/repos/{full_name}/check-runs/{check_run_id}", body=fields).data


def check_runs_for(http: Http, full_name: str, sha: str, app_id: str | None = None) -> list[dict]:
    query = {"filter": "latest"}
    if app_id:
        query["app_id"] = app_id
    return http.paginate(f"/repos/{full_name}/commits/{sha}/check-runs", key="check_runs", **query)
