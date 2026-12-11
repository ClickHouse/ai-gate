"""``gh api`` in-process (aigate/ghhttp.py) against a real local HTTP/1.1
server: the same requests gh sends, the same answers gh gives (stdout, the
stderr text callers match on, the exit status), one kept-alive connection."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aigate import ghhttp, github

# Captured from api.github.com (gh api -i), 2026-12-04: the Link header of a
# paginated list, a REST 404 body, a 422 body without per-error messages and
# a GraphQL reply carrying errors.
REAL_LINK = (
    '<{base}/repositories/1454061443/commits?per_page=1&page=2>; rel="next", '
    '<{base}/repositories/1454061443/commits?per_page=1&page=27>; rel="last"'
)
REAL_404 = {
    "message": "Not Found",
    "documentation_url": "https://docs.github.com/rest/repos/repos#get-a-repository",
    "status": "404",
}
REAL_422 = {
    "message": "Validation Failed",
    "errors": [{"resource": "Search", "field": "q", "code": "missing"}],
    "documentation_url": "https://docs.github.com/v3/search",
    "status": "422",
}
REAL_GRAPHQL_ERRORS = {
    "data": {"a": None, "b": None},
    "errors": [
        {
            "type": "NOT_FOUND",
            "path": ["a"],
            "message": "Could not resolve to a Repository with the name 'o/x'.",
        },
        {
            "type": "NOT_FOUND",
            "path": ["b"],
            "message": "Could not resolve to a Repository with the name 'o/y'.",
        },
    ],
}


class Server:
    """Answers from ``routes``: ``(method, path) -> (status, headers, body)``."""

    def __init__(self) -> None:
        self.routes: dict = {}
        self.requests: list[dict] = []
        self.connections = 0
        self.delay = 0.0
        self.close_after_each = False
        # Close the connection after answering WITHOUT saying so: the client
        # keeps it as alive, as when GitHub drops an idle connection.
        self.drop_silently = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                outer.connections += 1
                super().setup()

            def log_message(self, *args) -> None:
                pass

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": body,
                    }
                )
                if outer.delay:
                    time.sleep(outer.delay)
                route = outer.routes.get((self.command, self.path))
                if route is None:
                    route = (404, {}, REAL_404)
                answered = route(self) if callable(route) else route
                if answered is None:
                    return  # the route wrote its own (broken) reply
                status, headers, payload = answered
                data = (
                    payload
                    if isinstance(payload, bytes)
                    else json.dumps(payload).encode()
                )
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v.format(base=outer.base))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                if outer.close_after_each:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(data)
                if outer.drop_silently:
                    self.close_connection = True

            do_GET = do_POST = do_PATCH = do_PUT = _answer  # noqa: N815

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(monkeypatch):
    srv = Server()
    monkeypatch.setattr(ghhttp, "_SCHEME", "http")
    monkeypatch.setattr(ghhttp, "API_HOST", "127.0.0.1")
    monkeypatch.setattr(ghhttp, "_PORT", srv.port)
    monkeypatch.setattr(ghhttp, "_local", threading.local())
    monkeypatch.setenv("AIGATE_GITHUB_HTTP", "1")
    monkeypatch.setenv("GH_TOKEN", "t0ken")
    for name in ("GH_HOST", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    # Never fall back to a real `gh` by accident.
    monkeypatch.setattr(
        github.subprocess,
        "run",
        lambda *a, **k: pytest.fail(f"gh ran: {a[0]}"),
    )
    yield srv
    srv.stop()


def test_a_read_sends_what_gh_sends_and_answers_like_gh(server):
    server.routes[("GET", "/repos/o/r/pulls/7")] = (200, {}, {"number": 7})
    assert github.gh_json(["repos/o/r/pulls/7"]) == {"number": 7}
    sent = server.requests[0]
    assert sent["headers"]["Authorization"] == "token t0ken"
    assert sent["headers"]["Accept"] == "application/vnd.github+json"
    assert sent["body"] == b""


def test_a_review_post_5xx_keeps_gh_stderr_and_carries_the_request_id(server):
    server.routes[("POST", "/repos/o/r/pulls/7/reviews")] = (
        502,
        {"X-GitHub-Request-Id": "REQ-9"},
        {"message": "Server Error", "secret": "ghs_" + "b" * 16},
    )
    proc = github._run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            "repos/o/r/pulls/7/reviews",
            "-f",
            "commit_id=" + "a" * 40,
            "-f",
            "event=APPROVE",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert proc.stderr == "gh: Server Error (HTTP 502)\n"
    assert proc.github_request_id == "REQ-9"
    assert "ghs_" in proc.stdout  # the body stays on stdout; the log redacts it


def test_a_404_reads_as_gh_s_own_error(server):
    proc = github._run(["gh", "api", "repos/o/r"], capture_output=True, text=True)
    assert proc.returncode == 1
    assert proc.stderr == "gh: Not Found (HTTP 404)\n"  # what gh printed
    assert json.loads(proc.stdout) == REAL_404  # gh prints the body too
    with pytest.raises(github.GitHubError) as exc:
        github.gh_json(["repos/o/r/commits/abc"])
    assert github._is_missing(exc.value)


def test_a_422_without_messages_reads_as_gh_s_own_error(server):
    server.routes[("GET", "/search/issues?q=")] = (422, {}, REAL_422)
    proc = github._run(
        ["gh", "api", "search/issues?q="], capture_output=True, text=True
    )
    assert proc.returncode == 1
    assert proc.stderr == "gh: Validation Failed (HTTP 422)\n"


def test_a_422_with_error_messages_prints_only_the_top_message(server):
    # Captured: gh ignores the per-error messages when there is a top one.
    body = {
        "message": "Validation Failed",
        "errors": [
            {
                "message": "The listed users and repositories cannot be searched.",
                "resource": "Search",
                "field": "q",
                "code": "invalid",
            }
        ],
        "status": "422",
    }
    server.routes[("GET", "/search/issues?q=x")] = (422, {}, body)
    proc = github._run(
        ["gh", "api", "search/issues?q=x"], capture_output=True, text=True
    )
    assert proc.stderr == "gh: Validation Failed (HTTP 422)\n"


@pytest.mark.parametrize(
    "message",
    [
        "API rate limit exceeded for installation ID 1.",
        "You have exceeded a secondary rate limit.",
    ],
)
def test_a_rate_limited_403_stays_transient(server, message):
    server.routes[("GET", "/orgs/o/teams/t/members")] = (403, {}, {"message": message})
    with pytest.raises(github.GitHubError) as exc:
        github.gh_json(["orgs/o/teams/t/members"])
    assert not github._is_forbidden(exc.value)


def test_a_permission_403_is_a_refusal(server):
    server.routes[("GET", "/orgs/o/teams/t/members")] = (
        403,
        {},
        {"message": "Resource not accessible by integration"},
    )
    with pytest.raises(github.GitHubError) as exc:
        github.gh_json(["orgs/o/teams/t/members"])
    assert github._is_forbidden(exc.value)


def test_paginate_slurp_follows_github_s_link_header(server):
    server.routes[("GET", "/repos/o/r/pulls/7/files")] = (
        200,
        {"Link": REAL_LINK},
        [{"filename": "a"}],
    )
    server.routes[("GET", "/repositories/1454061443/commits?per_page=1&page=2")] = (
        200,
        {},
        [{"filename": "b"}],
    )
    pages = github.gh_json(["repos/o/r/pulls/7/files", "--paginate", "--slurp"])
    assert pages == [[{"filename": "a"}], [{"filename": "b"}]]
    assert server.connections == 1


def test_a_page_off_the_api_host_is_left_to_gh(server):
    # Never fetched from here (the token stays on the API host); gh, which
    # repeats the read from the start, decides as it always did.
    server.routes[("GET", "/repos/o/r/pulls")] = (
        200,
        {"Link": '<https://elsewhere.example/x?page=2>; rel="next"'},
        [],
    )
    cmd = ["gh", "api", "repos/o/r/pulls", "--paginate", "--slurp"]
    with pytest.raises(ghhttp.HandedToGhError):
        ghhttp.run(cmd, 5)
    assert len(server.requests) == 1


def test_a_read_redirect_off_the_api_host_is_left_to_gh(server):
    server.routes[("GET", "/repos/o/r")] = (
        302,
        {"Location": "https://elsewhere.example/r"},
        {"message": "Found"},
    )
    with pytest.raises(ghhttp.HandedToGhError):
        ghhttp.run(["gh", "api", "repos/o/r"], 5)


def test_a_malformed_redirect_is_left_to_gh_for_a_read(server):
    server.routes[("GET", "/repos/o/r")] = (302, {"Location": "http://[bad"}, {})
    with pytest.raises(ghhttp.HandedToGhError):
        ghhttp.run(["gh", "api", "repos/o/r"], 5)


def test_a_malformed_next_link_is_left_to_gh(server):
    server.routes[("GET", "/repos/o/r/pulls")] = (
        200,
        {"Link": '<http://[bad>; rel="next"'},
        [],
    )
    with pytest.raises(ghhttp.HandedToGhError):
        ghhttp.run(["gh", "api", "repos/o/r/pulls", "--paginate", "--slurp"], 5)


def test_a_handed_over_read_gets_only_the_time_left(server, monkeypatch):
    server.routes[("GET", "/repos/o/r")] = (
        302,
        {"Location": "https://elsewhere.example/r"},
        {"message": "Found"},
    )
    server.delay = 0.3
    given = []

    def fake_gh(cmd, timeout, **kwargs):
        given.append(timeout)
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(github.subprocess, "run", fake_gh)
    assert github.gh_json(["repos/o/r"]) == {}
    assert given and given[0] < github.GH_TIMEOUT_SECONDS - 0.25


def test_pages_of_a_write_are_never_sent_from_here(server):
    cmd = ["gh", "api", "--method", "POST", "repos/o/r/x", "--paginate", "--slurp"]
    assert ghhttp.run(cmd, 5) is None
    assert server.requests == []


def test_a_transport_error_says_only_what_gh_says(server, monkeypatch):
    # Callers match stderr for "404": an exception's byte counts (here
    # "404 more expected") must never reach it.
    def cut(*a, **k):
        raise ghhttp.http.client.IncompleteRead(b"x" * 12, 404)

    monkeypatch.setattr(ghhttp.http.client.HTTPConnection, "getresponse", cut)
    proc = github._run(["gh", "api", "repos/o/r"], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "404" not in proc.stderr
    assert proc.stderr.startswith("error connecting to api.github.com")


def test_get_with_fields_sends_a_query_string(server):
    # read_config_text: `--method GET -f ref=...` (a POST there would 404).
    content = base64.b64encode(b"level: 5\n").decode()
    server.routes[("GET", "/repos/o/r/contents/.github/ai-gate.yml?ref=main")] = (
        200,
        {},
        {"content": content},
    )
    assert github.read_config_text("o/r", "main", ".github/ai-gate.yml") == (
        "level: 5\n"
    )
    assert github.read_config_text("o/r", "main", "CODEOWNERS") is None


def test_search_sends_gh_s_query_encoding(server):
    # Sorted by key, as gh sends them.
    server.routes[("GET", "/search/issues?per_page=100&q=repo%3Ao%2Fr+is%3Apr+abc")] = (
        200,
        {},
        {"total_count": 0, "incomplete_results": False, "items": []},
    )
    data = github.gh_json(
        [
            "search/issues",
            "--method",
            "GET",
            "-f",
            "q=repo:o/r is:pr abc",
            "-f",
            "per_page=100",
        ]
    )
    assert data["items"] == []


def test_a_post_nests_bracketed_fields_like_gh(server):
    server.routes[("POST", "/repos/o/r/check-runs")] = (201, {}, {"id": 99})
    run_id = github.post_check_run(
        "o/r", "a" * 40, "ai-review-gate", "completed", "success", "T", "S"
    )
    assert run_id == 99
    body = json.loads(server.requests[0]["body"])
    assert body == {
        "name": "ai-review-gate",
        "head_sha": "a" * 40,
        "status": "completed",
        "output": {"title": "T", "summary": "S"},
        "conclusion": "success",
    }
    assert server.requests[0]["headers"]["Content-Type"].startswith("application/json")


def test_graphql_sends_typed_variables(server):
    server.routes[("POST", "/graphql")] = (200, {}, {"data": {"ok": True}})
    data = github.gh_json(
        ["graphql", "-f", "query=q($n:Int!){x}", "-F", "owner=o", "-F", "number=7"]
    )
    assert data == {"data": {"ok": True}}
    body = json.loads(server.requests[0]["body"])
    assert body == {"query": "q($n:Int!){x}", "variables": {"owner": "o", "number": 7}}


def test_graphql_errors_fail_like_gh(server):
    server.routes[("POST", "/graphql")] = (200, {}, REAL_GRAPHQL_ERRORS)
    proc = github._run(
        ["gh", "api", "graphql", "-f", "query=q"], capture_output=True, text=True
    )
    assert proc.returncode == 1
    # gh prints each message on its own line (observed).
    assert proc.stderr == (
        "gh: Could not resolve to a Repository with the name 'o/x'.\n"
        "Could not resolve to a Repository with the name 'o/y'.\n"
    )


def test_reads_share_one_kept_alive_connection(server):
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    for _ in range(5):
        github.gh_json(["repos/o/r"])
    assert server.connections == 1


def test_a_connection_the_server_closes_is_replaced(server):
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    server.close_after_each = True
    for _ in range(3):
        github.gh_json(["repos/o/r"])
    assert server.connections == 3 and len(server.requests) == 3


def test_an_idle_connection_dropped_by_the_server_is_retried_once(server):
    server.routes[("GET", "/repos/o/r")] = (200, {}, {"n": 1})
    server.drop_silently = True  # each connection dropped after one answer
    github.gh_json(["repos/o/r"])
    time.sleep(0.1)  # the server has closed it by now
    assert github.gh_json(["repos/o/r"]) == {"n": 1}
    assert len(server.requests) == 2 and server.connections == 2


def test_a_write_never_reuses_or_retries_a_connection(server, monkeypatch):
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    server.routes[("POST", "/repos/o/r/issues/7/comments")] = (201, {}, {})
    github.gh_json(["repos/o/r"])
    github.create_issue_comment("o/r", 7, "hello")
    github.create_issue_comment("o/r", 7, "again")
    # One kept-alive read connection, and a fresh one for each write.
    assert server.connections == 3

    sends = []
    real_request = ghhttp.http.client.HTTPConnection.request

    def counted(self, method, *a, **k):
        sends.append(method)
        return real_request(self, method, *a, **k)

    def boom(*a, **k):
        raise ConnectionResetError("reset")

    monkeypatch.setattr(ghhttp.http.client.HTTPConnection, "request", counted)
    monkeypatch.setattr(ghhttp.http.client.HTTPConnection, "getresponse", boom)
    with pytest.raises(github.GitHubError, match="error connecting"):
        github.create_issue_comment("o/r", 7, "once")
    assert sends == ["POST"]  # sent once, never again


def test_a_read_redirect_is_followed_on_the_api_host(server):
    server.routes[("GET", "/repos/o/old")] = (
        301,
        {"Location": "{base}/repositories/5"},
        {"message": "Moved Permanently"},
    )
    server.routes[("GET", "/repositories/5")] = (200, {}, {"id": 5})
    assert github.gh_json(["repos/o/old"]) == {"id": 5}


def test_a_hung_call_becomes_gh_s_timeout_error(server, monkeypatch):
    monkeypatch.setattr(github, "GH_TIMEOUT_SECONDS", 0.3)
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    server.delay = 1.0
    with pytest.raises(github.GitHubError, match="timed out"):
        github.gh_json(["repos/o/r"])


def _cut_short(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "100")
    handler.end_headers()
    handler.wfile.write(b'{"partial":')
    handler.close_connection = True


def test_a_reply_cut_short_is_a_github_error_not_a_crash(server):
    server.routes[("GET", "/repos/o/r")] = _cut_short
    with pytest.raises(github.GitHubError, match="error connecting"):
        github.gh_json(["repos/o/r"])
    # Forgotten, not reused: the next read opens a new connection.
    server.routes[("GET", "/repos/o/r")] = (200, {}, {"ok": 1})
    assert github.gh_json(["repos/o/r"]) == {"ok": 1}


def _trickle(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "40")
    handler.end_headers()
    for _ in range(40):
        handler.wfile.write(b" ")
        handler.wfile.flush()
        time.sleep(0.05)
    handler.close_connection = True


def test_the_timeout_covers_the_whole_reply_not_each_gap(server, monkeypatch):
    # Bytes every 50 ms never trip a per-read timeout of 0.3 s, but the whole
    # reply takes 2 s: gh's process would have been stopped at 0.3 s.
    monkeypatch.setattr(github, "GH_TIMEOUT_SECONDS", 0.3)
    server.routes[("GET", "/repos/o/r")] = _trickle
    started = time.monotonic()
    with pytest.raises(github.GitHubError, match="timed out"):
        github.gh_json(["repos/o/r"])
    assert time.monotonic() - started < 1.0


def _slow_headers(handler):
    handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
    for i in range(40):
        handler.wfile.write(f"X-Pad-{i}: x\r\n".encode())
        handler.wfile.flush()
        time.sleep(0.05)
    handler.wfile.write(b"Content-Length: 2\r\n\r\n{}")
    handler.close_connection = True


def test_the_timeout_covers_trickling_headers_too(server, monkeypatch):
    monkeypatch.setattr(github, "GH_TIMEOUT_SECONDS", 0.3)
    server.routes[("GET", "/repos/o/r")] = _slow_headers
    started = time.monotonic()
    with pytest.raises(github.GitHubError, match="timed out"):
        github.gh_json(["repos/o/r"])
    assert time.monotonic() - started < 1.0


def test_a_connection_failure_is_a_transient_error(server, monkeypatch):
    monkeypatch.setattr(ghhttp, "_PORT", 1)  # nothing listens there
    with pytest.raises(github.GitHubError, match="error connecting"):
        github.gh_json(["repos/o/r"])


def test_timing_and_counters_still_see_every_call(server):
    github.reset_call_counts()
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    github.gh_json(["repos/o/r"])
    with pytest.raises(github.GitHubError):
        github.gh_json(["repos/o/missing"])
    timing = github.call_timing(5)
    assert timing["calls"]["rest"] == 2
    statuses = sorted(s["status"] for s in timing["slowest"])
    assert statuses == ["404", "ok"]


# --- what is left to gh ------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["repos/o/r", "--jq", ".x"],
        ["repos/o/r", "-H", "Accept: x"],
        ["repos/o/r", "--paginate"],  # without --slurp gh merges arrays itself
        ["repos/{owner}/{repo}"],
        ["graphql", "-F", "query=@q.graphql"],
        ["repos/o/r", "-f", "a[]=1"],
        ["graphql", "--paginate", "--slurp", "-f", "query=q"],
        ["https://api.github.com/repos/o/r"],
        ["repos/o/r name"],
        ["repos/o/r/contents/caf\u00e9.md"],
        ["graphql", "-f", "query=q", "-F", "n=" + "0" * 20 + "7"],  # gh's Atoi
        ["graphql", "-f", "query=q", "-F", "n=" + "9" * 5000],
    ],
)
def test_anything_else_runs_gh(monkeypatch, args):
    monkeypatch.setenv("AIGATE_GITHUB_HTTP", "1")
    monkeypatch.setenv("GH_TOKEN", "t")
    assert ghhttp.run(["gh", "api", *args], 5) is None


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"AIGATE_GITHUB_HTTP": "0", "GH_TOKEN": "t"},
        {"AIGATE_GITHUB_HTTP": "1"},
        {"AIGATE_GITHUB_HTTP": "1", "GH_TOKEN": "t", "GH_HOST": "ghe.example"},
        {"AIGATE_GITHUB_HTTP": "1", "GH_TOKEN": "t", "HTTPS_PROXY": "http://p"},
    ],
)
def test_off_unless_switched_on_with_a_token_for_github_com(monkeypatch, env):
    for name in (
        "AIGATE_GITHUB_HTTP",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_HOST",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert not ghhttp.enabled()


def test_off_means_gh_runs_exactly_as_before(monkeypatch):
    monkeypatch.delenv("AIGATE_GITHUB_HTTP", raising=False)
    ran = []

    def fake(cmd, **kwargs):
        ran.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(github.subprocess, "run", fake)
    assert github.gh_json(["repos/o/r"]) == {}
    assert ran == [
        (
            ["gh", "api", "repos/o/r"],
            {
                "capture_output": True,
                "text": True,
                "timeout": github.GH_TIMEOUT_SECONDS,
            },
        )
    ]


def test_github_token_is_used_when_gh_token_is_not_set(server, monkeypatch):
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "actions")
    server.routes[("GET", "/repos/o/r")] = (200, {}, {})
    github.gh_json(["repos/o/r"])
    assert server.requests[0]["headers"]["Authorization"] == "token actions"


def test_an_approve_path_makes_no_subprocess_and_one_connection(server):
    """A representative approve path's reads (pull, reviews, check runs,
    files, permission, rules) and its POST: 0 gh processes, 2 connections
    (one kept-alive for the reads, one fresh for the write), against a
    server answering in 50 ms like a fast GitHub."""
    server.delay = 0.05
    reads = [
        "repos/o/r/pulls/7",
        "repos/o/r/pulls/7/reviews?per_page=100",
        "repos/o/r/commits/abc/check-runs?per_page=100",
        "repos/o/r/pulls/7/files",
        "repos/o/r/collaborators/u/permission",
        "repos/o/r/rules/branches/main",
    ] * 3
    for path in reads:
        server.routes[("GET", "/" + path)] = (200, {}, {})
    server.routes[("POST", "/repos/o/r/pulls/7/reviews")] = (200, {}, {"id": 1})
    started = time.monotonic()
    for path in reads:
        github.gh_json([path])
    github.gh_json(
        [
            "--method",
            "POST",
            "repos/o/r/pulls/7/reviews",
            "-f",
            "commit_id=abc",
            "-f",
            "event=APPROVE",
        ]
    )
    took = time.monotonic() - started
    assert server.connections == 2
    # 19 calls at 50 ms each, with no per-call process or handshake.
    assert took < 19 * 0.05 + 1.0
    assert urllib.parse.urlsplit(server.base).hostname == "127.0.0.1"


# --- the real API, opt-in -----------------------------------------------------


@pytest.mark.skipif(
    not os.environ.get("AIGATE_LIVE_REPO"),
    reason="set AIGATE_LIVE_REPO=owner/repo (and GH_TOKEN) to compare with gh",
)
def test_live_in_process_answers_match_gh(monkeypatch):
    """The same reads through ``gh`` and in-process give the same JSON, and a
    missing object the same stderr:
        AIGATE_LIVE_REPO=owner/repo GH_TOKEN=... pytest -k live_in_process"""
    slug = os.environ["AIGATE_LIVE_REPO"]
    calls = [
        [f"repos/{slug}"],
        [f"repos/{slug}/commits?per_page=2", "--paginate", "--slurp"],
        [f"repos/{slug}/pulls?state=all&per_page=3"],
    ]
    monkeypatch.setattr(ghhttp, "_local", threading.local())

    def both(args):
        monkeypatch.delenv("AIGATE_GITHUB_HTTP", raising=False)
        via_gh = github._run(["gh", "api", *args], capture_output=True, text=True)
        monkeypatch.setenv("AIGATE_GITHUB_HTTP", "1")
        here = github._run(["gh", "api", *args], capture_output=True, text=True)
        return via_gh, here

    for args in calls:
        via_gh, here = both(args)
        assert here.returncode == via_gh.returncode == 0
        assert json.loads(here.stdout) == json.loads(via_gh.stdout)
    via_gh, here = both([f"repos/{slug}/commits/{'0' * 40}"])
    assert here.returncode == via_gh.returncode == 1
    assert here.stderr.strip() == via_gh.stderr.strip()


def _close_and_trickle(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "40")
    handler.send_header("Connection", "close")
    handler.end_headers()
    for _ in range(40):
        handler.wfile.write(b" ")
        handler.wfile.flush()
        time.sleep(0.05)
    handler.close_connection = True


def test_the_timeout_holds_for_a_connection_close_reply(server, monkeypatch):
    # http.client hands the socket to the reply and forgets it on the
    # connection: the watchdog must still reach it.
    monkeypatch.setattr(github, "GH_TIMEOUT_SECONDS", 0.3)
    server.routes[("GET", "/repos/o/r")] = _close_and_trickle
    started = time.monotonic()
    with pytest.raises(github.GitHubError, match="timed out"):
        github.gh_json(["repos/o/r"])
    assert time.monotonic() - started < 1.0


def test_a_late_watchdog_never_cuts_a_finished_call():
    class Sock:
        shut = 0

        def shutdown(self, how):
            Sock.shut += 1

    conn = ghhttp.http.client.HTTPConnection("x")
    watch = ghhttp._Watch(conn)
    watch.sock = Sock()
    watch.finish()
    watch.shut()  # the timer thread ran after the call was over
    assert Sock.shut == 0


def test_connect_attempts_share_the_deadline(monkeypatch):
    # Two addresses that never answer: the second gets what is left, not a
    # fresh full timeout.
    monkeypatch.setattr(
        ghhttp.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (
                ghhttp.socket.AF_INET,
                ghhttp.socket.SOCK_STREAM,
                6,
                "",
                ("192.0.2.1", 443),
            ),
            (
                ghhttp.socket.AF_INET,
                ghhttp.socket.SOCK_STREAM,
                6,
                "",
                ("192.0.2.2", 443),
            ),
        ],
    )
    given = []

    class Blackhole:
        def __init__(self, *a):
            self.t = None

        def settimeout(self, t):
            self.t = t
            given.append(t)

        def connect(self, addr):
            time.sleep(self.t)
            raise TimeoutError("timed out")

        def close(self):
            pass

    monkeypatch.setattr(ghhttp.socket, "socket", Blackhole)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        ghhttp._bounded_connect(time.monotonic() + 0.3)(("api.github.com", 443))
    assert time.monotonic() - started < 0.5
    # Each address gets its share of what is left, not all of it.
    assert given[0] < 0.2


def test_a_307_redirect_resends_a_write_like_gh(server):
    server.routes[("POST", "/repos/o/old/issues/7/comments")] = (
        307,
        {"Location": "{base}/repositories/5/issues/7/comments"},
        {"message": "Temporary Redirect"},
    )
    server.routes[("POST", "/repositories/5/issues/7/comments")] = (201, {}, {})
    github.create_issue_comment("o/old", 7, "hi")
    assert json.loads(server.requests[-1]["body"]) == {"body": "hi"}


def test_a_301_on_a_write_is_answered_not_turned_into_a_get(server):
    server.routes[("POST", "/repos/o/old/issues/7/comments")] = (
        301,
        {"Location": "{base}/repositories/5/issues/7/comments"},
        {"message": "Moved Permanently"},
    )
    with pytest.raises(github.GitHubError, match="Moved Permanently"):
        github.create_issue_comment("o/old", 7, "hi")
    assert len(server.requests) == 1


def test_the_handshake_gets_only_what_the_connect_left(monkeypatch):
    monkeypatch.setattr(
        ghhttp.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (
                ghhttp.socket.AF_INET,
                ghhttp.socket.SOCK_STREAM,
                6,
                "",
                ("192.0.2.1", 443),
            )
        ],
    )
    given = []

    class Slow:
        def __init__(self, *a):
            pass

        def settimeout(self, t):
            given.append(t)

        def connect(self, addr):
            time.sleep(0.2)

        def close(self):
            pass

    monkeypatch.setattr(ghhttp.socket, "socket", Slow)
    ghhttp._bounded_connect(time.monotonic() + 0.3)(("api.github.com", 443))
    assert given[0] > 0.25 and given[-1] < 0.15


def test_the_carry_over_s_paged_graphql_goes_through_unchanged(server, monkeypatch):
    # previous_heads pages its GraphQL read (strings with -f, the number and
    # the include flags with -F): in-process it sends the same variables gh
    # would, typed the same way, and an errors reply fails the same way.
    seen = []

    def read(fetch, head):
        seen.append(fetch({"after": "Y3Vyc29yOjI=", "withForcePushes": True}))
        seen.append(fetch({"after": None, "withCommits": False}))
        return []

    monkeypatch.setattr(github, "read_previous_heads", read)
    server.routes[("POST", "/graphql")] = (200, {}, {"data": {"repository": {}}})
    assert github.previous_heads("123/r", 7, "a" * 40) == []
    bodies = [json.loads(r["body"]) for r in server.requests]
    assert bodies[0]["variables"] == {
        "owner": "123",  # an all-digit owner stays a string
        "name": "r",
        "number": 7,
        "after": "Y3Vyc29yOjI=",
        "withForcePushes": True,
    }
    assert bodies[1]["variables"] == {
        "owner": "123",
        "name": "r",
        "number": 7,
        "withCommits": False,
    }
    server.routes[("POST", "/graphql")] = (200, {}, REAL_GRAPHQL_ERRORS)
    with pytest.raises(github.GitHubError, match="Could not resolve"):
        github.previous_heads("o/r", 7, "a" * 40)


def test_a_redirect_without_a_location_is_answered_not_repeated(server):
    server.routes[("POST", "/repos/o/r/issues/7/comments")] = (
        307,
        {},
        {"message": "Temporary Redirect"},
    )
    with pytest.raises(github.GitHubError, match="Temporary Redirect"):
        github.create_issue_comment("o/r", 7, "hi")
    assert len(server.requests) == 1


def test_a_stalled_name_lookup_is_cut_at_the_deadline(monkeypatch):
    monkeypatch.setattr(
        ghhttp.socket, "getaddrinfo", lambda *a, **k: time.sleep(1.0) or []
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        ghhttp._bounded_connect(time.monotonic() + 0.2)(("api.github.com", 443))
    assert time.monotonic() - started < 0.5


def test_graphql_queries_share_the_kept_connection(server):
    server.routes[("POST", "/graphql")] = (200, {}, {"data": {}})
    for _ in range(3):
        github.gh_json(["graphql", "-f", "query=query { viewer { login } }"])
    assert server.connections == 1


@pytest.mark.parametrize(
    "query",
    [
        "mutation { x }",
        "# a comment\nmutation { x }",
        "fragment F on T { a }\nmutation M { x { ...F } }",
    ],
)
def test_a_graphql_mutation_is_a_write(server, query):
    server.routes[("POST", "/graphql")] = (200, {}, {"data": {}})
    for _ in range(2):
        github.gh_json(["graphql", "-f", f"query={query}"])
    assert server.connections == 2


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("7", 7),
        ("-3", -3),
        ("+7", 7),
        (str(2**63 - 1), 2**63 - 1),  # int64's largest
        (str(2**63), str(2**63)),  # past int64: a string
        (chr(0x667), chr(0x667)),  # not an ASCII digit
        ("x", "x"),
    ],
)
def test_typed_fields_convert_like_gh(value, sent):
    assert ghhttp._typed(value) == sent


def test_a_shut_tls_socket_reads_as_a_timeout_not_a_crash(monkeypatch):
    # An SSLSocket shut by the watchdog makes the next read raise ValueError.
    class Conn:
        sock = None

        def request(self, *a, **k):
            pass

        delay = 0.0

        def getresponse(self):
            time.sleep(Conn.delay)
            raise ValueError("Read on closed or unwrapped SSL socket.")

        def close(self):
            pass

    monkeypatch.setattr(ghhttp, "_connection", lambda fresh, timeout: (Conn(), False))
    monkeypatch.setattr(ghhttp, "_token", lambda: "t")
    with pytest.raises(ghhttp.TransportError):
        ghhttp._send("GET", "/x", None, time.monotonic() + 5, False)
    # The same error once the deadline has passed is the watchdog's doing.
    Conn.delay = 0.05
    with pytest.raises(ghhttp.TimedOutError):
        ghhttp._send("GET", "/x", None, time.monotonic() + 0.01, False)


def test_operation_name_stays_at_the_top_like_gh(server):
    server.routes[("POST", "/graphql")] = (200, {}, {"data": {}})
    github.gh_json(
        ["graphql", "-f", "query=query A { a } query B { b }", "-f", "operationName=A"]
    )
    body = json.loads(server.requests[0]["body"])
    assert body == {"query": "query A { a } query B { b }", "operationName": "A"}


def test_a_long_idle_kept_connection_is_not_reused(server, monkeypatch):
    # A middlebox may have dropped it silently: a fresh one is opened.
    server.routes[("GET", "/repos/o/r")] = (200, {}, {"n": 1})
    github.gh_json(["repos/o/r"])
    monkeypatch.setattr(ghhttp, "KEPT_IDLE_SECONDS", 0.05)
    time.sleep(0.1)
    assert github.gh_json(["repos/o/r"]) == {"n": 1}
    assert server.connections == 2


def test_a_slow_read_on_a_kept_connection_is_waited_for_not_resent(server):
    server.routes[("GET", "/repos/o/r")] = (200, {}, {"n": 1})
    github.gh_json(["repos/o/r"])
    server.delay = 0.5
    assert github.gh_json(["repos/o/r"]) == {"n": 1}
    assert len(server.requests) == 2 and server.connections == 1


def test_an_unusable_address_family_moves_on(monkeypatch):
    monkeypatch.setattr(
        ghhttp.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (ghhttp.socket.AF_INET6, ghhttp.socket.SOCK_STREAM, 6, "", ("::1", 1)),
            (ghhttp.socket.AF_INET, ghhttp.socket.SOCK_STREAM, 6, "", ("192.0.2.1", 1)),
        ],
    )
    made = []

    class Sock:
        def __init__(self, family, *a):
            if family == ghhttp.socket.AF_INET6:
                raise OSError(97, "Address family not supported by protocol")
            made.append(family)

        def settimeout(self, t):
            pass

        def connect(self, addr):
            pass

    monkeypatch.setattr(ghhttp.socket, "socket", Sock)
    ghhttp._bounded_connect(time.monotonic() + 1)(("api.github.com", 443))
    assert made == [ghhttp.socket.AF_INET]


@pytest.mark.parametrize(
    "bad",
    [
        "http://127.0.0.1:bad/r",
        "http://127.0.0.1:1/r",
        "http://127.0.0.1:0/r",
        "https://127.0.0.1/r",
    ],
)
def test_a_write_never_follows_a_malformed_or_other_port_redirect(server, bad):
    server.routes[("POST", "/repos/o/r/issues/7/comments")] = (
        307,
        {"Location": bad},
        {"message": "Temporary Redirect"},
    )
    with pytest.raises(github.GitHubError, match="Temporary Redirect"):
        github.create_issue_comment("o/r", 7, "hi")
    assert len(server.requests) == 1


def test_a_relative_redirect_stays_on_the_connection(server):
    server.routes[("GET", "/repos/o/old")] = (301, {"Location": "/repositories/5"}, {})
    server.routes[("GET", "/repositories/5")] = (200, {}, {"id": 5})
    assert github.gh_json(["repos/o/old"]) == {"id": 5}
