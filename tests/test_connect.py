"""Connecting to GitHub on a network that loses some new connections."""
import http.client
import socket
import threading
import time

import pytest

from oarbank_ci import github


@pytest.fixture
def flaky(monkeypatch):
    """The next `n` connection attempts fail with `exc`; then a request is answered from a socket pair."""
    state = {"fail": 0, "exc": TimeoutError("timed out"), "tries": 0, "requests": []}

    def connect(self):
        state["tries"] += 1
        if state["tries"] <= state["fail"]:
            raise state["exc"]
        self.sock, far = socket.socketpair()

        def serve():
            data = b""
            while b"\r\n\r\n" not in data:
                data += far.recv(65536)
            head, _, body = data.partition(b"\r\n\r\n")          # all of it: closing early breaks the sender's pipe
            size = next((int(h.split(b":")[1]) for h in head.split(b"\r\n") if h.lower().startswith(b"content-length:")), 0)
            while len(body) < size:
                body += far.recv(65536)
            state["requests"].append(data)
            far.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{\"ok\": true}")
            far.close()
        threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(github, "DEFAULT_OPENER", None)
    return state


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("exc", [TimeoutError("timed out"), ConnectionResetError(54, "reset")])
def test_lost_connections_are_tried_again_and_the_request_sent_once(flaky, method, exc):
    flaky.update(fail=len(github.CONNECT_TIMEOUTS_S) - 1, exc=exc)
    r = github.Http("t").request(method, "/x", {"a": 1} if method == "POST" else None)
    assert r.status == 200 and flaky["tries"] == 4
    assert len(flaky["requests"]) == 1 and flaky["requests"][0].startswith(method.encode())


def test_a_dead_network_is_a_transient_error(flaky):
    flaky["fail"] = 99
    with pytest.raises(github.GitHubError) as e:
        github.Http("t").request("GET", "/x")
    assert e.value.transient and flaky["tries"] == len(github.CONNECT_TIMEOUTS_S)


def test_a_refused_host_or_bad_certificate_is_not_tried_again(flaky):
    flaky.update(fail=99, exc=OSError("Tunnel connection failed: 403 Forbidden"))
    with pytest.raises(github.GitHubError, match="403"):
        github.Http("t").request("GET", "/x")
    assert flaky["tries"] == 1
