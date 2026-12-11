"""``gh api`` in this process, over one kept-alive HTTPS connection.

Every ``gh api`` call used to be its own ``gh`` process: a process start, a
token read and a TLS handshake per request, about a second each. With
``AIGATE_GITHUB_HTTP=1`` and a token in ``GH_TOKEN`` (or ``GITHUB_TOKEN``),
``github._run`` sends the request from here instead and answers exactly as
``gh`` would: a ``CompletedProcess`` with the body on stdout, ``gh``'s
``gh: <message> (HTTP <status>)`` on stderr and exit status 1 on an HTTP
error or a GraphQL ``errors`` reply, so every caller's error handling reads
the same text it always did.

Only the ``gh api`` arguments the gate and the approver use are handled:
one endpoint, ``--method``/``-X``, ``-f``/``--raw-field``, ``-F``/``--field``
(numbers, ``true``/``false``/``null``, one level of ``key[sub]``),
``--paginate --slurp`` on REST, and ``graphql``. Anything else returns
``None`` and the caller runs ``gh`` itself, as it does when the switch is
off, no token is set, ``GH_HOST`` names another host or a proxy is
configured.

Reads reuse one connection per thread (a stale one is replaced once). A write
always opens a fresh connection and is never retried here: a request that
may have reached GitHub must not be sent twice.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse

SWITCH_ENV = "AIGATE_GITHUB_HTTP"
API_HOST = "api.github.com"
# Patched by tests to a local plain-HTTP server; production is always HTTPS.
_SCHEME = "https"
_PORT: int | None = None

_USER_AGENT = "aigate"
# What gh prints when it cannot reach GitHub.
_CONNECT_FAILED = (
    f"error connecting to {API_HOST}\n"
    "check your internet connection or https://githubstatus.com\n"
)
# A kept connection idle longer than this is not reused: a middlebox may have
# dropped it without a word, and a read on it would only wait out the call's
# whole timeout. Calls within a run follow each other far closer than this.
KEPT_IDLE_SECONDS = 30.0
_MAX_REDIRECTS = 5
# strconv.Atoi: an optional sign and ASCII digits, within Go's int64.
_INT = re.compile(r"[+-]?[0-9]+")
_INT64 = (-(2**63), 2**63 - 1)
# Any mutation anywhere makes a GraphQL document a write (fails closed: a
# comment or a fragment ahead of it changes nothing).
_MUTATION = re.compile(r"\bmutation\b")
_NESTED = re.compile(r"([^\[\]]+)\[([^\[\]]*)\]")
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
# Characters that cannot go into a request line as they are.
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")

_local = threading.local()
_tls_context: ssl.SSLContext | None = None


def _tls() -> ssl.SSLContext:
    """One TLS context per process: loading the CA bundle is not free."""
    global _tls_context
    if _tls_context is None:
        _tls_context = ssl.create_default_context()
    return _tls_context


class TimedOutError(Exception):
    """The call ran past its deadline (the caller's ``gh`` timeout)."""


def enabled() -> bool:
    if os.environ.get(SWITCH_ENV, "").strip() != "1":
        return False
    if not _token():
        return False
    host = os.environ.get("GH_HOST", "").strip().lower()
    if host and host != "github.com":
        return False
    return not any(
        os.environ.get(name)
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    )


def _token() -> str:
    # gh's own precedence for github.com.
    return (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


class _Request:
    def __init__(self) -> None:
        self.endpoint: str | None = None
        self.method: str | None = None
        self.raw: list[tuple[str, str]] = []
        self.typed: list[tuple[str, str]] = []
        self.paginate = False
        self.slurp = False


def parse(cmd: list[str]) -> _Request | None:
    """The request ``gh api <args>`` would send; ``None`` if not handled here."""
    if [str(a) for a in cmd[:2]] != ["gh", "api"]:
        return None
    req = _Request()
    args = [str(a) for a in cmd[2:]]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--method", "-X"):
            if i + 1 >= len(args):
                return None
            req.method = args[i + 1].upper()
            i += 2
        elif arg.startswith("--method="):
            req.method = arg.split("=", 1)[1].upper()
            i += 1
        elif arg in ("-f", "--raw-field", "-F", "--field"):
            if i + 1 >= len(args) or "=" not in args[i + 1]:
                return None
            key, value = args[i + 1].split("=", 1)
            (req.raw if arg in ("-f", "--raw-field") else req.typed).append(
                (key, value)
            )
            i += 2
        elif arg == "--paginate":
            req.paginate = True
            i += 1
        elif arg == "--slurp":
            req.slurp = True
            i += 1
        elif arg.startswith("-") or req.endpoint is not None:
            return None  # a flag (or a second endpoint) this does not handle
        else:
            req.endpoint = arg
            i += 1
    if not req.endpoint or "{" in req.endpoint:
        return None  # gh would fill {owner}/{repo} placeholders
    if (
        "://" in req.endpoint
        or not req.endpoint.isascii()
        or _UNSAFE.search(req.endpoint)
    ):
        return None  # a full URL, or characters gh would encode its own way
    if req.paginate != req.slurp:
        return None  # only ``--paginate --slurp`` is used, and handled
    if req.paginate and req.endpoint == "graphql":
        return None
    for _, value in req.typed:
        if value.startswith("@") or "{" in value:
            return None  # a file read or a placeholder: gh's own magic
        if len(value) > 20 and _INT.fullmatch(value):
            return None  # zero-padded or huge: left to gh's own strconv.Atoi
    return req


def _typed(value: str) -> object:
    """``-F``'s conversion, as gh does it."""
    if value == "true":
        return True
    if value == "false":
        return False
    if value == "null":
        return None
    # ``parse`` leaves numbers longer than 20 characters to gh.
    if (
        len(value) <= 20
        and _INT.fullmatch(value)
        and _INT64[0] <= int(value) <= _INT64[1]
    ):
        return int(value)
    return value


def _fields(req: _Request) -> dict | None:
    """The fields as gh nests them; ``None`` for a shape not handled here."""
    out: dict = {}
    pairs = [(k, v) for k, v in req.raw] + [(k, _typed(v)) for k, v in req.typed]
    for key, value in pairs:
        nested = _NESTED.fullmatch(key)
        if nested:
            outer, inner = nested.groups()
            if not inner:
                return None  # ``key[]`` arrays are not used
            slot = out.setdefault(outer, {})
            if not isinstance(slot, dict):
                return None
            slot[inner] = value
        elif "[" in key or "]" in key:
            return None
        else:
            out[key] = value
    return out


def _connection(fresh: bool, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
    """This thread's connection (reused unless ``fresh``) and whether it was reused."""
    if not fresh:
        kept = getattr(_local, "conn", None)
        idle = time.monotonic() - getattr(_local, "used_at", 0.0)
        if kept is not None and idle > KEPT_IDLE_SECONDS:
            _drop()
            kept = None
        if kept is not None:
            kept.timeout = timeout
            if kept.sock is not None:
                kept.sock.settimeout(timeout)
            return kept, True
    conn: http.client.HTTPConnection
    if _SCHEME == "https":
        conn = http.client.HTTPSConnection(
            API_HOST,
            _PORT or 443,
            timeout=timeout,
            context=_tls(),
        )
    else:
        conn = http.client.HTTPConnection(API_HOST, _PORT or 80, timeout=timeout)
    if not fresh:
        _local.conn = conn
    return conn, False


def _bounded_connect(deadline: float):
    """``socket.create_connection`` whose attempts share ``deadline``: each
    resolved address gets only what is left, never the full timeout again.
    The name lookup runs on a helper thread the call stops waiting for at
    the deadline."""

    def create(address, timeout=None, source_address=None, **_):
        host, port = address
        last: OSError | None = None
        addresses = _resolve(host, port, deadline)
        for i, (family, kind, proto, _name, addr) in enumerate(addresses):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("connect ran past the deadline")
            try:
                # Inside the try: an address family the host cannot use
                # (IPv6 switched off) moves on to the next address.
                sock = socket.socket(family, kind, proto)
            except OSError as exc:
                last = exc
                continue
            # An even share of what is left per address still to try: one
            # blackholed address never takes the time the next one needs.
            sock.settimeout(left / (len(addresses) - i))
            try:
                sock.connect(addr)
                # The TLS handshake that follows waits on this timeout, with
                # no watchdog able to reach the socket meanwhile: only what
                # is left.
                rest = deadline - time.monotonic()
                if rest <= 0:
                    raise TimeoutError("connect ran past the deadline")
                sock.settimeout(rest)
                return sock
            except OSError as exc:
                last = exc
                sock.close()
        raise last or OSError(f"no address for {host}")

    return create


def _resolve(host: str, port: int, deadline: float) -> list:
    """``getaddrinfo`` that gives up at ``deadline``: a stalled resolver
    cannot be interrupted, so it is waited for on a daemon thread instead."""
    found: list = []
    failed: list[BaseException] = []

    def lookup() -> None:
        try:
            found.extend(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except BaseException as exc:  # handed to the caller below
            failed.append(exc)

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        raise TimeoutError(f"resolving {host} ran past the deadline")
    if failed:
        raise failed[0]
    return found


def _drop() -> None:
    conn = getattr(_local, "conn", None)
    _local.conn = None
    if conn is not None:
        with contextlib.suppress(OSError):
            conn.close()


class TransportError(OSError):
    """The connection failed or the response was cut short (gh exits 1)."""


def _read_body(
    resp: http.client.HTTPResponse, sock: socket.socket | None, deadline: float
) -> bytes:
    """The whole body, never past ``deadline``: a body that keeps trickling
    in is cut off there, as gh's process would be. A body shorter than its
    ``Content-Length`` is a cut-short reply, never a short success."""
    chunks: list[bytes] = []
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimedOutError()
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.settimeout(left)
        chunk = resp.read1(65536)  # what has arrived, not a full 64 KiB
        if not chunk:
            break
        chunks.append(chunk)
    data = b"".join(chunks)
    declared = resp.getheader("Content-Length")
    bodiless = (
        resp.status in (204, 304)
        or getattr(resp, "_method", "") == "HEAD"
        or bool(getattr(resp, "chunked", False))  # chunked wins over a length
    )
    if (
        not bodiless
        and declared is not None
        and declared.isdigit()
        and len(data) != int(declared)
    ):
        raise http.client.IncompleteRead(data, int(declared) - len(data))
    return data


def _send(
    method: str, path: str, body: bytes | None, deadline: float, read: bool
) -> tuple[int, dict[str, str], bytes]:
    """One request; a ``read`` (a GET, or a GraphQL query: safe to repeat)
    reuses the kept connection and, when that failed, is sent once more on a
    new one. A write gets a fresh connection and is never sent twice. Raises
    ``TimedOutError`` past ``deadline`` (connect, headers and body together)
    and ``TransportError`` for a failed connection or a cut-short reply."""
    headers = {
        "Authorization": f"token {_token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": _USER_AGENT,
    }
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    for attempt in (1, 2):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimedOutError()
        conn, reused = _connection(not read, left)
        conn._create_connection = _bounded_connect(deadline)  # type: ignore[attr-defined]
        # A socket timeout bounds each wait, not the call: a server that
        # trickles its headers or body could outlast the deadline. At the
        # deadline the watchdog shuts the socket, which ends any read.
        watch = _Watch(conn)
        watchdog = threading.Timer(left, watch.shut)
        watchdog.daemon = True
        watchdog.start()
        try:
            conn.request(method, path, body=body, headers=headers)
            # Held here: a Connection: close reply takes the socket away from
            # ``conn`` but still reads from it.
            watch.sock = conn.sock
            resp = conn.getresponse()
            data = _read_body(resp, watch.sock, deadline)
            if watch.fired:
                # Shut at the deadline just as the body ended: a body with
                # no length could look whole. Never take it as an answer.
                raise TimedOutError()
        except (TimeoutError, TimedOutError) as exc:
            _close(conn, read)
            raise TimedOutError() from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # RemoteDisconnected, a reset, a reply cut short (IncompleteRead),
            # a garbled status line, a socket shut under a read: the
            # connection is not reused either way.
            _close(conn, read)
            if watch.fired or time.monotonic() >= deadline:
                raise TimedOutError() from exc  # the watchdog shut it
            if read and reused and attempt == 1:
                continue
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            watch.finish()
            watchdog.cancel()
        found = {k.lower(): v for k, v in resp.getheaders()}
        if not read or resp.will_close:
            _close(conn, read)
        else:
            _local.used_at = time.monotonic()
        return resp.status, found, data
    raise AssertionError("unreachable")  # pragma: no cover


class _Watch:
    """What the deadline watchdog shuts, and whether the call it guards is
    over: one that already finished is never shut, however late the timer
    thread runs, so a kept connection is never cut under the next call."""

    def __init__(self, conn: http.client.HTTPConnection) -> None:
        self.conn = conn
        self.sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._over = False
        self.fired = False

    def shut(self) -> None:
        with self._lock:
            if self._over:
                return
            self.fired = True
            sock = self.sock or self.conn.sock
            if sock is not None:
                # The plain socket's shutdown, not an SSLSocket's (that one
                # unwraps it, and the reader would see a ValueError): the
                # reader gets an OSError, like any dropped connection.
                with contextlib.suppress(OSError, ValueError):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def finish(self) -> None:
        with self._lock:
            self._over = True


def _close(conn: http.client.HTTPConnection, read: bool) -> None:
    """Forget a read connection (the next read opens a new one), or close a
    write's own."""
    if read:
        _drop()
    else:
        with contextlib.suppress(OSError):
            conn.close()


def _messages(parsed: object) -> list[str]:
    errors = parsed.get("errors") if isinstance(parsed, dict) else None
    out = []
    for err in errors if isinstance(errors, list) else []:
        if isinstance(err, dict) and err.get("message"):
            out.append(str(err["message"]))
        elif isinstance(err, str):
            out.append(err)
    return out


def _error_text(status: int, data: bytes) -> str:
    """What gh prints on stderr for an HTTP error (observed from gh itself):
    ``gh: Not Found (HTTP 404)``; with no top-level message, each error's
    message on its own line; with neither, ``gh: HTTP <status>``."""
    try:
        parsed = json.loads(data or b"null")
    except ValueError:
        parsed = None
    message = parsed.get("message") if isinstance(parsed, dict) else None
    if message:
        return f"gh: {message} (HTTP {status})\n"
    messages = _messages(parsed)
    if messages:
        return "gh: " + "\n".join(messages) + "\n"
    return f"gh: HTTP {status}\n"


def _graphql_errors(data: bytes) -> str | None:
    """gh's stderr for a GraphQL reply carrying ``errors`` (it exits 1)."""
    try:
        parsed = json.loads(data or b"null")
    except ValueError:
        return None
    if not (isinstance(parsed, dict) and parsed.get("errors")):
        return None
    messages = _messages(parsed) or ["GraphQL error"]
    return "gh: " + "\n".join(messages) + "\n"


class HandedToGhError(Exception):
    """A read met something only gh does (a page or redirect off the API
    host) part-way: the caller runs gh for it, with what is left of the
    call's time. Only a read: repeating it is harmless."""


def _authority() -> str:
    return f"{API_HOST}:{_PORT}" if _PORT else API_HOST


def _path_of(url: str) -> str | None:
    """The request path for an absolute API URL on our host; else ``None``."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        port = parts.port  # raises for a port that is not a number
    except ValueError:
        return None
    # The very connection this client makes: same scheme, host and port.
    # Anything else (http:// in production, another port) is not the API.
    ours = _PORT or (443 if _SCHEME == "https" else 80)
    if (
        parts.scheme != _SCHEME
        or host != API_HOST
        or (ours if port is None else port) != ours
    ):
        return None
    return parts.path + (f"?{parts.query}" if parts.query else "")


def run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    """``gh api`` for ``cmd`` in this process; ``None`` when gh must run it
    (nothing was sent).

    Raises ``TimedOutError`` when the call (all its pages) passes ``timeout``,
    and ``HandedToGhError`` when a read must be finished by gh after all.
    """
    req = parse(cmd)
    if req is None:
        return None
    fields = _fields(req)
    if fields is None:
        return None
    deadline = time.monotonic() + timeout
    graphql = req.endpoint == "graphql"
    method = req.method or ("POST" if (fields or graphql) else "GET")
    # A GraphQL query reads; only a mutation writes.
    query_text = str(fields.get("query", "")) if graphql else ""
    read = method == "GET" or (graphql and not _MUTATION.search(query_text))
    if req.paginate and method != "GET":
        return None  # pages of a write: nothing sent, gh decides
    path = "/" + str(req.endpoint).lstrip("/")
    body: bytes | None = None
    if graphql:
        if method != "POST":
            return None
        # gh keeps query and operationName at the top; the rest are variables.
        top = ("query", "operationName")
        variables = {k: v for k, v in fields.items() if k not in top}
        payload: dict = {"query": fields.get("query", "")}
        if "operationName" in fields:
            payload["operationName"] = fields["operationName"]
        if variables:
            payload["variables"] = variables
        body = json.dumps(payload).encode()
    elif fields and method == "GET":
        flat = []
        for key, value in fields.items():
            if isinstance(value, dict):
                return None
            flat.append((key, _query_value(value)))
        sep = "&" if "?" in path else "?"
        # Sorted by key, as Go's url.Values.Encode sends them.
        path += sep + urllib.parse.urlencode(sorted(flat, key=lambda kv: kv[0]))
    elif fields:
        body = json.dumps(fields).encode()
    pages: list[object] = []
    try:
        while True:
            status, headers, data = _follow(method, path, body, deadline, read)
            if status >= 300:
                proc = _done(cmd, 1, data, _error_text(status, data))
                # The review POST logs this on a 5xx (ghapi._log_review_server_error).
                # stderr stays gh's own text; the id is not part of that text.
                if status >= 500:
                    proc.github_request_id = headers.get("x-github-request-id", "")  # type: ignore[attr-defined]
                return proc
            if graphql:
                problem = _graphql_errors(data)
                if problem is not None:
                    return _done(cmd, 1, data, problem)
            if not req.paginate:
                return _done(cmd, 0, data, "")
            try:
                pages.append(json.loads(data or b"null"))
            except ValueError:
                return _done(cmd, 1, data, "gh: invalid JSON in a page\n")
            found = _NEXT.search(headers.get("link") or "")
            if not found:
                return _done(cmd, 0, json.dumps(pages).encode(), "")
            following = _path_of(found.group(1))
            if following is None:
                raise HandedToGhError()  # pages are reads: gh may read them all again
            path = following
    except OSError as exc:  # TransportError, or a failed connect
        # gh's own words, and nothing else: callers match stderr for "404",
        # so an exception's byte counts or line numbers must never reach it.
        del exc
        return _done(cmd, 1, b"", _CONNECT_FAILED)


def _query_value(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    return str(value)


def _follow(
    method: str, path: str, body: bytes | None, deadline: float, read: bool
) -> tuple[int, dict[str, str], bytes]:
    """``_send``, following redirects on the API host as gh's Go client does:
    307 and 308 for every method (same method, same body: the first request
    was not acted on), 301, 302 and 303 for reads only (Go would turn a
    write into a GET; such a write is answered with its redirect status)."""
    for _ in range(_MAX_REDIRECTS + 1):
        status, headers, data = _send(method, path, body, deadline, read)
        if status in (307, 308) or (status in (301, 302, 303) and method == "GET"):
            pass
        else:
            return status, headers, data
        location = headers.get("location")
        if not location:
            return status, headers, data  # Go returns it as it is, too
        try:
            joined = urllib.parse.urljoin(f"{_SCHEME}://{_authority()}{path}", location)
        except ValueError:
            joined = ""  # a malformed Location: not ours to follow
        target = _path_of(joined)
        if target is None:
            if read:
                raise HandedToGhError()  # off the API host: gh's to follow
            return status, headers, data
        path = target
    return status, headers, data


def _done(
    cmd: list[str], code: int, data: bytes, stderr: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        cmd, code, stdout=data.decode("utf-8", errors="replace"), stderr=stderr
    )
