"""oarbank-ci-setup: create the GitHub App this module reports through, in one browser round trip.

GitHub's App manifest flow (https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):
this tool serves a one-button page on 127.0.0.1, the button posts the App's manifest to GitHub, you confirm the name on
GitHub, GitHub redirects back here with a one-time code, and the tool trades the code for the App's id and private key.
The key is written to a file only you can read and never printed. The tool then prints the oarbank commands that hand
the key and id to the module, and the link that installs the App on your repositories.

    oarbank-ci-setup [--org ORG] [--name NAME] [--github https://github.com] [--key-dir DIR] [--no-browser]

Nothing is sent anywhere but GitHub. The App gets the narrowest permissions CI needs: checks (write), contents,
pull requests and issues (read; issue comments carry `/ci` commands), metadata (read). It subscribes to no webhooks:
the module polls, so no inbound port is opened on your machines.
"""
from __future__ import annotations

import argparse
import html
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from . import MODULE_ID

MODULE_NAME = MODULE_ID.rsplit(".", 1)[-1]
PERMISSIONS = {"checks": "write", "contents": "read", "metadata": "read", "pull_requests": "read", "issues": "read"}
TIMEOUT_S = 900


def manifest(name: str, redirect_url: str, homepage: str) -> dict:
    return {
        "name": name,
        "url": homepage,
        "description": "Self-hosted CI on your own machines, run by Oarbank. Reports each job as a check run.",
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": PERMISSIONS,
        "default_events": [],
        "hook_attributes": {"url": homepage, "active": False},
    }


def new_app_url(github: str, org: str | None) -> str:
    base = github.rstrip("/")
    return f"{base}/organizations/{urllib.parse.quote(org)}/settings/apps/new" if org else f"{base}/settings/apps/new"


def api_base(github: str) -> str:
    base = github.rstrip("/")
    return "https://api.github.com" if base == "https://github.com" else f"{base}/api/v3"


def convert(api: str, code: str, opener=None) -> dict:
    """Trade the manifest flow's one-time code for the App (id, slug, pem, html_url ...). No auth needed: the code is."""
    req = urllib.request.Request(f"{api}/app-manifests/{urllib.parse.quote(code)}/conversions", data=b"", method="POST",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "oarbank-ci-setup",
                                          "X-GitHub-Api-Version": "2022-11-28"})
    with (opener or urllib.request.build_opener()).open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def save_key(app: dict, key_dir: Path) -> Path:
    key_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = key_dir / f"{app['slug']}.private-key.pem"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(app["pem"])
    return path


def next_steps(app: dict, key_path: Path) -> str:
    install = f"{app['html_url'].rstrip('/')}/installations/new"
    return f"""
GitHub App "{app['name']}" created (id {app['id']}).

1. Install it on the repositories CI should run for:
   {install}

2. Give the module the App's id and key (run these where the oarbank CLI talks to your coordinator):
   oarbank settings set github_app_id {app['id']} --module {MODULE_NAME}
   oarbank secret set {MODULE_NAME} github_app_key < {key_path}

3. Optional: limit CI to some repositories (default: every repository the App is installed on):
   oarbank settings set repos owner/repo,owner/other --module {MODULE_NAME}

4. Add .oarbank/ci.toml to a repository (docs/add-a-repo.md) and push. The checks appear on the commit.

The key file {key_path} is readable only by you. Once the secret is set you can delete it, or keep it somewhere safe:
GitHub cannot show it again (you can always generate a new one on the App's settings page).
"""


class _Flow:
    def __init__(self, name: str, github: str, org: str | None):
        self.state = secrets.token_urlsafe(24)
        self.name, self.github, self.org = name, github, org
        self.code: str | None = None
        self.error: str | None = None
        self.done = threading.Event()
        self.redirect = ""


def _handler(flow: _Flow, homepage: str):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):                      # quiet
            pass

        def _send(self, status: int, body: str):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):                               # noqa: N802
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                man = html.escape(json.dumps(manifest(flow.name, flow.redirect, homepage)), quote=True)
                action = html.escape(new_app_url(flow.github, flow.org) + "?state=" + flow.state, quote=True)
                self._send(200, f"""<!doctype html><meta charset="utf-8"><title>Create the CI GitHub App</title>
<body style="font:16px system-ui;max-width:40em;margin:4em auto">
<h1>Create the CI GitHub App</h1>
<p>GitHub will ask you to confirm the App's name. It gets: checks (write); contents, pull requests, issues, metadata
(read); no webhooks.</p>
<form method="post" action="{action}"><input type="hidden" name="manifest" value="{man}">
<button style="font-size:1.1em;padding:.5em 1em">Create on GitHub</button></form></body>""")
                return
            if u.path == "/callback":
                if q.get("state", [""])[0] != flow.state:
                    self._send(400, "<p>This answer is not for this setup run (state mismatch). Start again.</p>")
                    return
                flow.code = q.get("code", [""])[0] or None
                if not flow.code:
                    flow.error = "GitHub sent no code"
                flow.done.set()                          # before the reply: whoever reads it sees the flow done
                self._send(200, "<p>Done. Go back to the terminal.</p>")
                return
            self._send(404, "<p>Not found</p>")

    return H


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="oarbank-ci-setup", description=__doc__.split("\n")[0])
    ap.add_argument("--org", help="create the App under this organization (default: your user account)")
    ap.add_argument("--name", default="Oarbank CI", help="the App's name (must be unique on GitHub)")
    ap.add_argument("--github", default="https://github.com", help="GitHub or GitHub Enterprise Server URL")
    ap.add_argument("--homepage", default="https://github.com/roeehrl/oarbank-module-ci")
    ap.add_argument("--key-dir", default=str(Path.home() / ".config" / "oarbank-ci"), type=Path)
    ap.add_argument("--port", type=int, default=0, help="local port for GitHub's redirect (default: any free one)")
    ap.add_argument("--no-browser", action="store_true", help="print the URL instead of opening a browser")
    a = ap.parse_args(argv)

    flow = _Flow(a.name, a.github, a.org)
    srv = http.server.HTTPServer(("127.0.0.1", a.port), _handler(flow, a.homepage))
    port = srv.server_address[1]
    flow.redirect = f"http://127.0.0.1:{port}/callback"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    print(f"Open {url} and press \"Create on GitHub\" (waiting up to {TIMEOUT_S // 60} minutes) ...", flush=True)
    if not a.no_browser:
        webbrowser.open(url)
    try:
        if not flow.done.wait(TIMEOUT_S):
            print("Timed out waiting for GitHub. Run oarbank-ci-setup again.", file=sys.stderr)
            return 1
    except KeyboardInterrupt:
        return 130
    finally:
        srv.shutdown()
    if flow.error or not flow.code:
        print(f"Setup failed: {flow.error}", file=sys.stderr)
        return 1
    try:
        app = convert(api_base(a.github), flow.code)
    except Exception as e:                              # noqa: BLE001
        print(f"GitHub refused the conversion: {e}", file=sys.stderr)
        return 1
    key_path = save_key(app, a.key_dir)
    print(next_steps(app, key_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
