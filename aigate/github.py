"""GitHub I/O for the gate, through the ``gh`` CLI.

Every GitHub call goes through here, so the decision modules (``gate``,
``escalation``, ``ledger``, ``tiers``) stay free of I/O. In Actions, ``gh``
authenticates with ``GITHUB_TOKEN``. With ``AIGATE_GITHUB_HTTP=1`` the same
``gh api`` calls are sent from this process instead (``ghhttp``), answering
exactly as ``gh`` does.
"""

from __future__ import annotations

import base64
import heapq
import itertools
import json
import os
import re
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from . import ghhttp
from .gate import PENDING, SUCCESS, Signal

# Where GitHub looks for CODEOWNERS, in its own precedence order.
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


class GitHubError(RuntimeError):
    pass


class GitHubRefusalError(GitHubError):
    """A deliberate fail-closed refusal of what GitHub returned, not a failed read.

    For example, a file list at the API's listing cap. Retrying returns the same
    result, so callers treat it as a verdict rather than a transient error.
    """


@dataclass(frozen=True)
class PullRef:
    number: int
    head_sha: str
    base_ref: str
    # When the pull request was opened (ISO 8601), if the source carried it.
    created_at: str | None = None
    # The head branch name, if the source carried it (used to recognise stack
    # children whose base ends at this branch without spending commit lookups).
    head_ref: str | None = None
    # The pull request's own base commit SHA (``pull.base.sha``) or live
    # merge-base SHA with its diff base, used to bind App-posted gate checks to
    # the exact (pr, merge_base_sha, head_sha) diff.
    diff_base_sha: str | None = None
    # The pull request's own base branch name (``pull.base.ref``), distinct
    # from ``landing_branch`` on a native stack.
    diff_base_ref: str | None = None


_SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")


def merge_base_sha(slug: str, base_ref: str, head_sha: str) -> str | None:
    """Return the live merge-base commit OID of ``base_ref`` and ``head_sha``.

    Uses ``GET /repos/{slug}/compare/{base_ref}...{head_sha}``. Unlike
    ``pull.base.sha``, which can be a stale snapshot on GitHub's PR object, the
    merge-base stays invariant when unrelated commits advance ``main`` and
    changes immediately when a base branch is force-pushed or retargeted in a
    way that alters the PR's three-dot diff. Returns ``None`` on 404.
    """
    if not base_ref or not head_sha:
        return None
    ref = urllib.parse.quote(base_ref, safe="")
    head = urllib.parse.quote(head_sha, safe="")
    try:
        data = gh_json([f"repos/{slug}/compare/{ref}...{head}"])
    except GitHubError as exc:
        if _is_missing(exc):
            return None
        raise
    mb = (data.get("merge_base_commit") if isinstance(data, dict) else None) or {}
    sha = mb.get("sha") if isinstance(mb, dict) else None
    return sha.lower() if isinstance(sha, str) and _SHA40.match(sha) else None


def gate_external_id(
    pr_number: int, diff_base_sha: str | None, head_sha: str
) -> str | None:
    """Stable check-run ``external_id`` binding a verdict to ``(pr, base_sha, head_sha)``.

    Uses 16-hex SHA prefixes so the string stays well below GitHub's 100-char
    ``external_id`` limit even for multi-million PR numbers. Returns ``None``
    when either SHA is missing or not a 40-hex commit OID.
    """
    if (
        not isinstance(diff_base_sha, str)
        or not _SHA40.match(diff_base_sha)
        or not isinstance(head_sha, str)
        or not _SHA40.match(head_sha)
    ):
        return None
    return f"v1:pr={pr_number}:b={diff_base_sha[:16].lower()}:h={head_sha[:16].lower()}"


# Every gh call gets a timeout, so a hung gh fails this run instead of hanging
# the required workflow until the job times out.
GH_TIMEOUT_SECONDS = 60


# How many GitHub calls this process made, by budget: REST (the installation's
# shared hourly budget), the Search API (its own, much smaller one) and
# GraphQL (points). Every `gh` call goes through ``_run``, so this is exact.
_calls = {"rest": 0, "search": 0, "graphql": 0}

# What the calls cost in time, for the caller's timing line (``call_timing``):
# the total per budget, exact however many calls, and the slowest calls as a
# min-heap of ``(ms, n, (kind, method, template, status))``. The path is a
# template (``path_template``): no owner, name, number, commit or file.
_call_ms = {"rest": 0, "search": 0, "graphql": 0}
_slowest: list[tuple[int, int, tuple[str, str, str, str]]] = []
_SLOWEST_KEPT = 10
_seq = itertools.count()
# When this module was imported: the process's own time, which the caller
# subtracts from its wall time to see the start-up cost.
_STARTED = time.monotonic()

# The words of GitHub's API paths kept as they are; every other segment (an
# owner, a name, a number, a commit, a file path) becomes ``*``.
_PATH_WORDS = frozenset(
    {
        "app",
        "attempts",
        "branches",
        "check-runs",
        "check-suites",
        "codeowners",
        "collaborators",
        "comments",
        "commits",
        "compare",
        "contents",
        "deliveries",
        "dismissals",
        "errors",
        "events",
        "files",
        "git",
        "graphql",
        "heads",
        "hook",
        "installation",
        "installations",
        "issues",
        "labels",
        "members",
        "memberships",
        "merge",
        "orgs",
        "permission",
        "properties",
        "protection",
        "pulls",
        "ref",
        "refs",
        "repos",
        "repositories",
        "requested_reviewers",
        "reviews",
        "rules",
        "rulesets",
        "search",
        "status",
        "statuses",
        "teams",
        "timeline",
        "trees",
        "user",
        "users",
        "values",
        "access_tokens",
        "actions",
        "jobs",
        "rerun",
        "rerun-failed-jobs",
        "runs",
        "workflows",
    }
)
_HTTP_STATUS = re.compile(r"HTTP (\d{3})")


def _classify(cmd: list[str]) -> str:
    if "graphql" in cmd:
        return "graphql"
    if any(isinstance(a, str) and a.startswith("search/") for a in cmd):
        return "search"
    return "rest"


def call_counts() -> dict[str, int]:
    """Return a copy of the per-budget call counts since the last reset."""
    return dict(_calls)


def reset_call_counts() -> None:
    for key in _calls:
        _calls[key] = 0
        _call_ms[key] = 0
    _slowest.clear()


# After these words the next segment(s) are an identifier (a login, a name,
# a number, a commit), always ``*`` even when it reads like a word.
_ID_AFTER = {
    "repos": 2,
    "orgs": 1,
    "users": 1,
    "teams": 1,
    "pulls": 1,
    "issues": 1,
    "commits": 1,
    "comments": 1,
    "reviews": 1,
    "check-runs": 1,
    "check-suites": 1,
    "collaborators": 1,
    "members": 1,
    "memberships": 1,
    "labels": 1,
    "branches": 1,
    "statuses": 1,
    "installations": 1,
    "deliveries": 1,
    "rulesets": 1,
    "trees": 1,
    "runs": 1,
    "jobs": 1,
    "workflows": 1,
}
# After these, everything left is one identifier (a file path, a ref with
# slashes, ``a...b``): one ``*``.
_REST_AFTER = frozenset({"contents", "ref", "refs", "compare", "codeowners"})


def path_template(path: str) -> str:
    """``path`` with only GitHub's own words kept: safe to aggregate.

    ``repos/o/r/pulls/7/reviews?per_page=100`` is ``repos/*/*/pulls/*/reviews``.
    An identifier is masked by its position, so a repository named ``merge``
    or a login ``users`` never survives.
    """
    parts = [p for p in path.split("?", 1)[0].strip("/").split("/") if p]
    out: list[str] = []
    i = 0
    while i < len(parts):
        part = parts[i]
        if part not in _PATH_WORDS:
            out.append("*")
            i += 1
            continue
        out.append(part)
        i += 1
        if part in _REST_AFTER and i < len(parts) and part != "codeowners":
            out.append("*")
            break
        take = min(_ID_AFTER.get(part, 0), len(parts) - i)
        out.extend("*" * take)
        i += take
    return "/".join(out) or "?"


# The `gh api` flags that take a value (the next argument is not the endpoint).
_VALUE_FLAGS = frozenset(
    {
        "-X",
        "--method",
        "-q",
        "--jq",
        "-H",
        "--header",
        "-f",
        "--raw-field",
        "-F",
        "--field",
        "--input",
        "-t",
        "--template",
        "-p",
        "--preview",
        "--cache",
        "--hostname",
    }
)


def _endpoint(cmd: list[str]) -> str:
    """The endpoint of a ``gh api`` command: its one positional argument."""
    if cmd[:2] != ["gh", "api"]:
        return " ".join(str(a) for a in cmd[:2])
    args = [str(a) for a in cmd[2:]]
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _VALUE_FLAGS:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return "?"


def _method(cmd: list[str]) -> str:
    """The HTTP method ``gh api`` sends for ``cmd``."""
    args = [str(a) for a in cmd]
    for i, arg in enumerate(args):
        if arg in ("-X", "--method") and i + 1 < len(args):
            return args[i + 1].upper()
        if arg.startswith("--method="):
            return arg.split("=", 1)[1].upper()
    if "graphql" in args or any(
        a in ("-f", "-F", "--field", "--raw-field", "--input") for a in args
    ):
        return "POST"  # gh sends fields as a POST body unless told otherwise
    return "GET"


def _status(proc: subprocess.CompletedProcess[str]) -> str:
    if proc.returncode == 0:
        return "ok"
    found = _HTTP_STATUS.search(str(proc.stderr or ""))
    return found.group(1) if found else "error"


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    kind = _classify(cmd)
    _calls[kind] += 1
    started = time.monotonic()
    status = "error"
    try:
        timeout: float = GH_TIMEOUT_SECONDS
        try:
            proc = _in_process(cmd, kwargs)
        except ghhttp.HandedToGhError:
            # A read handed over part-way (a page off the API host) gets
            # only what is left of the one call's timeout.
            proc = None
            timeout = GH_TIMEOUT_SECONDS - (time.monotonic() - started)
            if timeout <= 0:
                raise subprocess.TimeoutExpired(cmd, GH_TIMEOUT_SECONDS) from None
        if proc is None:
            proc = subprocess.run(cmd, timeout=timeout, **kwargs)
        status = _status(proc)
        return proc
    except (subprocess.TimeoutExpired, ghhttp.TimedOutError) as exc:
        status = "timeout"
        raise GitHubError(
            f"{' '.join(cmd[:3])} timed out after {GH_TIMEOUT_SECONDS}s"
        ) from exc
    finally:
        _record(cmd, kind, status, int((time.monotonic() - started) * 1000))


def _in_process(
    cmd: list[str], kwargs: dict
) -> subprocess.CompletedProcess[str] | None:
    """``cmd`` answered by ``ghhttp`` (``AIGATE_GITHUB_HTTP=1``), or ``None``
    to run ``gh``: the switch off, no token, or a call it does not handle.
    Only the text-capturing calls every caller here makes are eligible."""
    if kwargs != {"capture_output": True, "text": True} or not ghhttp.enabled():
        return None
    return ghhttp.run(cmd, GH_TIMEOUT_SECONDS)


def _record(cmd: list[str], kind: str, status: str, ms: int) -> None:
    """Add one call to the timing totals; never fails the call it times."""
    _call_ms[kind] += ms  # first: the total stays exact whatever follows
    try:
        if len(_slowest) < _SLOWEST_KEPT or ms > _slowest[0][0]:
            endpoint = "graphql" if kind == "graphql" else _endpoint(cmd)
            entry = (
                ms,
                next(_seq),
                (kind, _method(cmd), path_template(endpoint), status),
            )
            if len(_slowest) < _SLOWEST_KEPT:
                heapq.heappush(_slowest, entry)
            else:
                heapq.heapreplace(_slowest, entry)
    except Exception:  # timing is never worth a failed call
        pass


def call_timing(slowest: int = 3) -> dict:
    """What this process's GitHub calls cost in time, for one timing line.

    ``ms`` totals per budget, the ``slowest`` calls, and ``process_ms``: the
    time since this module was imported (the caller's wall time minus this is
    the process's start-up).
    """
    worst = sorted(_slowest, key=lambda e: (-e[0], e[1]))[:slowest]
    return {
        "calls": dict(_calls),
        "ms": dict(_call_ms),
        "slowest": [
            {"call": f"{method} {template}", "kind": kind, "status": status, "ms": ms}
            for ms, _, (kind, method, template, status) in worst
        ],
        "process_ms": int((time.monotonic() - _STARTED) * 1000),
    }


# stderr fragments of a read that GitHub (or the network) dropped half way: an
# empty or cut-off body makes gh itself fail with "unexpected end of JSON
# input". A rerun of the same GET is safe and usually works, where a refusal
# makes a person rerun the whole gate.
_TRANSIENT_STDERR = (
    "unexpected end of JSON input",
    "HTTP 500",
    "HTTP 502",
    "HTTP 503",
    "HTTP 504",
    "connection reset",
    "unexpected EOF",
    "TLS handshake timeout",
)
GH_READ_ATTEMPTS = 3
_GH_RETRY_DELAYS_SECONDS = (1, 3)


def _is_transient(stderr: str) -> bool:
    return any(fragment in stderr for fragment in _TRANSIENT_STDERR)


def gh_json(args: list[str]) -> object:
    """Run ``gh api <args>`` and parse stdout as JSON.

    Every caller is a read, so a transient failure is retried a couple of times
    before it becomes a ``GitHubError``. Other failures (404, 403, a rate
    limit) are not retried.
    """
    for attempt in range(GH_READ_ATTEMPTS):
        proc = _run(
            ["gh", "api", *args],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            break
        stderr = proc.stderr.strip()
        if attempt == GH_READ_ATTEMPTS - 1 or not _is_transient(stderr):
            raise GitHubError(f"gh api {' '.join(args)} failed: {stderr}")
        time.sleep(_GH_RETRY_DELAYS_SECONDS[attempt])
    try:
        return json.loads(proc.stdout or "null")
    except json.JSONDecodeError as exc:
        raise GitHubError(f"gh api {' '.join(args)} returned non-JSON: {exc}") from exc


def read_event() -> dict:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        raise GitHubError(
            "GITHUB_EVENT_PATH is not set; this runs inside GitHub Actions."
        )
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise GitHubError("Event payload is not a JSON object.")
    return data


def repo_slug() -> str:
    slug = os.environ.get("GITHUB_REPOSITORY")
    if not slug:
        raise GitHubError("GITHUB_REPOSITORY is not set.")
    return slug


def resolve_pull(event: dict, slug: str) -> PullRef:
    """Find the pull request, head SHA and base branch for any trigger.

    ``check_run`` and ``status`` events (for a caller workflow triggered by
    them) do not always carry the pull request, so fall back to a lookup by
    commit.
    """
    pr = event.get("pull_request")
    if isinstance(pr, dict):
        return PullRef(
            pr["number"],
            pr["head"]["sha"],
            _landing_ref(pr, f"{slug}#{pr['number']}"),
            pr.get("created_at"),
            (pr.get("head") or {}).get("ref") or None,
            (pr.get("base") or {}).get("sha") or None,
            (pr.get("base") or {}).get("ref") or None,
        )

    check_run = event.get("check_run")
    if isinstance(check_run, dict):
        prs = check_run.get("pull_requests") or []
        if prs:
            # A check run's pull request entries are abbreviated and carry no
            # stack: where the pull request lands is read from the pull
            # request itself, as for every other trigger.
            p = prs[0]
            live = pull_ref(slug, p["number"])
            return PullRef(
                p["number"],
                p["head"]["sha"],
                live.base_ref,
                head_ref=live.head_ref or (p.get("head") or {}).get("ref") or None,
                diff_base_sha=live.diff_base_sha
                or (p.get("base") or {}).get("sha")
                or None,
                diff_base_ref=live.diff_base_ref
                or (p.get("base") or {}).get("ref")
                or None,
            )
        head_sha = check_run.get("head_sha")
        if head_sha:
            return _pull_for_sha(slug, head_sha)

    sha = event.get("sha")  # status event
    if sha:
        return _pull_for_sha(slug, sha)

    raise GitHubError("Could not find a pull request for this event.")


def _pull_for_sha(slug: str, sha: str) -> PullRef:
    data = gh_json([f"repos/{slug}/commits/{sha}/pulls"])
    if not isinstance(data, list) or not data:
        raise GitHubError(f"No open pull request found for commit {sha}.")
    p = data[0]
    return PullRef(
        p["number"],
        p["head"]["sha"],
        _landing_ref(p, f"{slug}#{p['number']}"),
        p.get("created_at"),
        (p.get("head") or {}).get("ref") or None,
        (p.get("base") or {}).get("sha") or None,
        (p.get("base") or {}).get("ref") or None,
    )


def open_pull_refs_for_sha(slug: str, sha: str) -> list[PullRef]:
    """Return every open pull request whose head commit is ``sha``.

    A check run attaches to a commit, so GitHub shows it on every pull request
    with that head. A second pull request from the same commit into a base with
    weaker config could otherwise produce a green that also applies to the real
    one. Callers take the strictest verdict across all of them.
    """
    data = gh_json([f"repos/{slug}/commits/{sha}/pulls"])
    out: list[PullRef] = []
    if isinstance(data, list):
        for p in data:
            if not isinstance(p, dict) or p.get("state") != "open":
                continue
            head = (p.get("head") or {}).get("sha")
            base = landing_branch(p)
            if head == sha and base is not None:
                out.append(
                    PullRef(
                        p["number"],
                        head,
                        base,
                        p.get("created_at"),
                        (p.get("head") or {}).get("ref") or None,
                        (p.get("base") or {}).get("sha") or None,
                        (p.get("base") or {}).get("ref") or None,
                    )
                )
    return out


# Pull requests whose commit list contains the SHA, not raw search hits. A
# hit may only mention the SHA in text, so it is verified before it counts
# (nerve-private #730 mentioned one SHA from 22 pull requests, none of which
# contained it). At most this many commit lists are read; an unfinished check
# fails closed.
_MAX_SHARED_HEAD_CANDIDATES = 20
_MAX_SHARED_HEAD_LOOKUPS = 40
# GitHub's pull request commits endpoint lists at most this many commits.
_PULL_COMMITS_CAP = 250
# How long a shared-commit answer is reused while the gate polls.
_SHARED_COMMIT_TTL_SECONDS = 120
_shared_commit_cache: dict[
    tuple[str, str, int, str | None, str | None], tuple[float, list[int]]
] = {}
# Why each listed pull request counts, for the gate's message: SAME_HEAD (an
# open one with this exact head) or CONTAINS (the commit is in its commits:
# its head at some point). Filled by ``other_pulls_containing``.
SAME_HEAD = "same head"
CONTAINS = "contains"
_shared_commit_reasons: dict[tuple[str, str, int], dict[int, str]] = {}


def shared_commit_reasons(slug: str, sha: str, number: int) -> dict[int, str]:
    """Why each pull request ``other_pulls_containing`` listed counts; may be empty."""
    return dict(_shared_commit_reasons.get((slug, sha, number), {}))


class NotIndexedYetError(GitHubError):
    """The commit search does not list this pull request yet."""


def _iso_epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo is not None else None


def other_pulls_containing(
    slug: str,
    sha: str,
    number: int,
    *,
    run_started_at: str | None = None,
    head_ref: str | None = None,
) -> list[int]:
    """Return every other pull request, open or closed, that contains ``sha``.

    A check run belongs to a commit, and a clean review leaves nothing on the
    pull request it reviewed. Bugbot reviews a pull request's head, so any
    pull request that ever had ``sha`` as its head still contains it, even
    after later pushes; one stacked on top of this branch does not.
    ``commits/{sha}/pulls`` lists open and merged pull requests; the commit
    search also finds closed ones. The search must list ``number`` itself,
    which shows the token can see pull requests and the index has caught up.

    ``run_started_at``: when the clean review being attributed started (ISO
    8601 UTC). Search hits created strictly after that could never have
    triggered that review, so they are skipped before spending commit-list
    lookups (which also keeps large stacks and SHA-mentioning stack tables
    under ``_MAX_SHARED_HEAD_LOOKUPS``). ``head_ref``: this pull request's
    head branch name; an associated pull request from ``commits/{sha}/pulls``
    whose base is ``head_ref`` and whose head is not ``sha`` is a child
    stacked on top of this branch and is skipped from ``associated`` (if the
    commit somehow appears in it, ``search/issues`` still finds it).
    """
    key = (slug, sha, number, run_started_at, head_ref)
    cached = _shared_commit_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _SHARED_COMMIT_TTL_SECONDS:
        return cached[1]

    found: set[int] = set()
    reasons: dict[int, str] = {}
    associated: set[int] = set()
    listed = gh_json([f"repos/{slug}/commits/{sha}/pulls"])
    for p in listed if isinstance(listed, list) else []:
        if not (isinstance(p, dict) and isinstance(p.get("number"), int)):
            continue
        if ((p.get("head") or {}).get("sha") or "").lower() == sha.lower():
            found.add(p["number"])
            reasons[p["number"]] = SAME_HEAD
        elif (
            head_ref
            and ((p.get("base") or {}).get("ref") or "") == head_ref
            and ((p.get("base") or {}).get("sha") or "").lower() == sha.lower()
        ):
            # Stacked directly on top of this PR's branch AND its base commit
            # tip literally IS sha: sha cannot be in this child's commits and
            # could never have been its head, so skip the extra commits lookup.
            continue
        else:
            # GitHub also associates a pull request whose BASE branch ends at
            # this commit (one stacked on top of this branch): that does not
            # contain the commit, and Bugbot never reviewed it as its head.
            # Confirm from its own commit list, like a search hit.
            associated.add(p["number"])
    data = gh_json(
        [
            "search/issues",
            "--method",
            "GET",
            "-f",
            f"q=repo:{slug} is:pr {sha}",
            "-f",
            "per_page=100",
        ]
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not isinstance(data, dict):
        raise GitHubError(f"searching for pull requests on {sha}: unexpected response")
    # GitHub sets incomplete_results when the search timed out. A retry can
    # return the full page, so this stays a transient error.
    if data.get("incomplete_results"):
        raise GitHubError(
            f"searching for pull requests on {sha[:8]}: incomplete results"
        )
    # A complete search that does not fit in the one page we asked for will
    # not shrink on a retry. Unseen hits may contain the commit, so this is
    # a verdict, not another attempt that lands in the dead-letter queue.
    total = data.get("total_count", 0)
    if isinstance(total, int) and total > len(items):
        raise GitHubRefusalError(
            f"searching for pull requests on {sha[:8]}: {total} hits, "
            f"more than one page of {len(items)}"
        )
    all_hits = {
        int(i["number"]) for i in items if isinstance(i, dict) and "number" in i
    }
    if number not in all_hits:
        raise NotIndexedYetError(
            f"the commit search does not list #{number} for {sha[:8]} yet"
        )
    run_epoch = _iso_epoch(run_started_at)
    hits: set[int] = set()
    for i in items:
        if not (isinstance(i, dict) and "number" in i):
            continue
        n = int(i["number"])
        if n == number:
            continue
        if run_epoch is not None:
            created = _iso_epoch(i.get("created_at"))
            if created is not None and created > run_epoch:
                # Opened after the reviewer run started: could never have
                # triggered that review.
                continue
        hits.add(n)
    candidates = (hits | associated) - found - {number}
    # Confirm the commit is in the pull request before it counts. The cap is
    # on pull requests that contain it, so a long list of text mentions is
    # not a shared head.
    confirmed = 0
    for lookups, n in enumerate(sorted(candidates)):
        if lookups >= _MAX_SHARED_HEAD_LOOKUPS:
            # The list will not shrink on a retry, so this is a verdict.
            raise GitHubRefusalError(
                f"{len(candidates)} pull requests mention {sha[:8]}; "
                f"checked {_MAX_SHARED_HEAD_LOOKUPS} without finishing"
            )
        commits = _gh_list(f"repos/{slug}/pulls/{n}/commits?per_page=100")
        if len(commits) >= _PULL_COMMITS_CAP:
            raise GitHubRefusalError(
                f"#{n} has too many commits to check for {sha[:8]}"
            )
        if any(isinstance(c, dict) and c.get("sha") == sha for c in commits):
            found.add(n)
            reasons.setdefault(n, CONTAINS)
            confirmed += 1
            if confirmed > _MAX_SHARED_HEAD_CANDIDATES:
                raise GitHubRefusalError(
                    f"more than {_MAX_SHARED_HEAD_CANDIDATES} other pull "
                    f"requests contain {sha[:8]}"
                )
    found.discard(number)
    result = sorted(found)
    _shared_commit_cache[key] = (time.monotonic(), result)
    _shared_commit_reasons[(slug, sha, number)] = {
        n: reasons.get(n, CONTAINS) for n in result
    }
    return result


# Timeline events that change a pull request's base branch or rewrite its
# history. A person's retarget is ``base_ref_changed``; GitHub's own (a native
# stack's next pull request when the one below merges, or the base branch
# deleted after a merge) is ``automatic_base_change_succeeded`` (and a failed
# attempt is counted too); a force-push to the base branch itself (verified
# live on branch-protection-canary#69) is ``base_ref_force_pushed``, which
# widens the pull request's diff without moving its head or firing
# ``base_ref_changed``. Each can change the diff under review without a push,
# so a review from before it is of another change.
#
# Note: ``base_ref_force_pushed`` invalidates prior reviews whenever the gate
# or proof re-evaluates; immediate re-evaluation upon a base-branch force-push
# requires the forced-push webhook handler (stacked PR #6685).
BASE_CHANGE_EVENTS = frozenset(
    {
        "base_ref_changed",
        "automatic_base_change_succeeded",
        "automatic_base_change_failed",
        "base_ref_force_pushed",
    }
)


def base_changes_from(events: object, *, strict: bool = False) -> list:
    """The ``carry.BaseChange`` entries among timeline ``events``, oldest first.

    Events of other kinds are left out, and so is a base change without a
    time, unless ``strict``: then that raises ``GitHubError`` (one that cannot
    be placed proves nothing).
    """
    from .carry import BaseChange

    found = []
    for event in events if isinstance(events, list) else []:
        if isinstance(event, dict) and event.get("event") in BASE_CHANGE_EVENTS:
            at = event.get("created_at")
            if isinstance(at, str) and at:
                found.append(BaseChange(at, str(event["event"])))
            elif strict:
                raise GitHubError("timeline: a base change without a time")
    return sorted(found, key=lambda c: c.created_at)


def _timeline_events(slug: str, number: int, *, strict: bool = False) -> list:
    pages = gh_json([f"repos/{slug}/issues/{number}/timeline", "--paginate", "--slurp"])
    if strict and (
        not isinstance(pages, list) or not all(isinstance(p, list) for p in pages)
    ):
        raise GitHubError("timeline: a page that is not a list")
    return [
        event
        for page in (pages if isinstance(pages, list) else [])
        for event in (page if isinstance(page, list) else [])
    ]


def base_changes(slug: str, number: int) -> list:
    """Every change of ``number``'s base on its timeline (``carry.BaseChange``);
    raises on a malformed page or one without a time."""
    return base_changes_from(_timeline_events(slug, number, strict=True), strict=True)


def last_base_change(slug: str, number: int) -> str | None:
    """Return when ``number``'s base branch was last changed, or ``None``."""
    changes = base_changes_from(_timeline_events(slug, number))
    return changes[-1].created_at if changes else None


def activity_from(data: object) -> list:
    """``repos/{slug}/activity`` entries as ``carry.BranchActivity``, newest
    first. Raises ``GitHubError`` on anything but a list of whole entries: a
    tip that cannot be read proves nothing."""
    from .carry import BranchActivity

    if not isinstance(data, list):
        raise GitHubError("branch activity: unexpected reply")
    found = []
    for entry in data:
        fields = (
            [entry.get(k) for k in ("timestamp", "activity_type", "before", "after")]
            if isinstance(entry, dict)
            else []
        )
        texts = [f for f in fields if isinstance(f, str) and f]
        if len(texts) != 4:
            raise GitHubError("branch activity: an entry without its tips or time")
        found.append(BranchActivity(*texts))
    return sorted(found, key=lambda a: a.timestamp, reverse=True)


def branch_activity(slug: str, ref: str) -> list:
    """The newest page of ``ref``'s activity (``carry.BranchActivity``)."""
    from .carry import BRANCH_ACTIVITY_PAGE

    query = urllib.parse.urlencode(
        {"ref": f"refs/heads/{ref}", "per_page": BRANCH_ACTIVITY_PAGE}
    )
    return activity_from(gh_json([f"repos/{slug}/activity?{query}"]))


def landing_branch(pull: dict) -> str | None:
    """The branch a pull request's change lands on, from a REST pull object.

    For a pull request in a native stack that is the stack's base, not the
    branch of the pull request below it: GitHub evaluates every pull request
    of a stack against the rules of the stack's base and merges the stack
    into it (docs: "Stacked pull requests"). Otherwise it is the base.
    """
    stack = pull.get("stack")
    if isinstance(stack, dict):
        ref = (stack.get("base") or {}).get("ref")
        if ref:
            return str(ref)
    return (pull.get("base") or {}).get("ref")


def _landing_ref(pull: dict, what: str) -> str:
    """``landing_branch``, or ``GitHubError`` when the reply names none."""
    ref = landing_branch(pull)
    if not ref:
        raise GitHubError(f"{what}: no base branch in the pull request")
    return ref


def pull_ref(slug: str, pr_number: int) -> PullRef:
    """Look a pull request up by number (for commands run outside an event)."""
    data = gh_json([f"repos/{slug}/pulls/{pr_number}"])
    if not isinstance(data, dict):
        raise GitHubError(f"Pull request {slug}#{pr_number} not found.")
    return PullRef(
        data["number"],
        data["head"]["sha"],
        _landing_ref(data, f"{slug}#{pr_number}"),
        data.get("created_at"),
        (data.get("head") or {}).get("ref") or None,
        (data.get("base") or {}).get("sha") or None,
        (data.get("base") or {}).get("ref") or None,
    )


def _gh_list(path: str) -> list:
    """Return every page of a list endpoint, flattened."""
    data = gh_json([path, "--paginate", "--slurp"])
    out: list = []
    if isinstance(data, list):
        for page in data:
            if isinstance(page, list):
                out.extend(page)
    return out


# A caller that holds the gate's configuration itself names a file with it
# here; every read of the gate configuration (``.github/ai-gate.yml``) then
# returns that file's text instead of the repository's, so all readers in the
# process agree. Unset, the repository's file is read as always.
CONFIG_FILE_ENV = "AIGATE_CONFIG_FILE"
_GATE_CONFIG_PATH = ".github/ai-gate.yml"  # gateconfig.GATE_CONFIG_PATH


def config_override() -> str | None:
    """The text of ``AIGATE_CONFIG_FILE``, or ``None`` when it is not set.

    A set but unreadable file raises ``GitHubError``: the caller meant to
    replace the repository's configuration, so falling back to it is wrong.
    """
    path = os.environ.get(CONFIG_FILE_ENV, "").strip()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        raise GitHubError(f"{CONFIG_FILE_ENV} is set but unreadable: {exc}") from exc


def read_config_text(slug: str, base_ref: str, path: str) -> str | None:
    """Fetch a file from the base branch, or ``None`` if it is absent.

    Reading from ``base_ref`` rather than the head means the pull request being
    judged cannot edit the configuration that judges it. For the gate's own
    configuration, ``AIGATE_CONFIG_FILE`` (``config_override``) replaces the
    repository's file entirely.
    """
    if path == _GATE_CONFIG_PATH:
        override = config_override()
        if override is not None:
            return override
    # `gh api` switches to POST when any `-f` field is passed, and a POST here
    # 404s, which would read as "file absent" and silently drop the config.
    # `--method GET` sends `ref` as a query parameter instead.
    proc = _run(
        [
            "gh",
            "api",
            # Encoded: a `#`, `?` or `%` in a file name must never turn the
            # request into a different file (or drop the `ref`).
            f"repos/{slug}/contents/{urllib.parse.quote(path, safe='/')}",
            "--method",
            "GET",
            "-f",
            f"ref={base_ref}",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        if "404" in proc.stderr or "Not Found" in proc.stderr:
            return None
        raise GitHubError(
            f"reading {path} from {base_ref} failed: {proc.stderr.strip()}"
        )
    try:
        payload = json.loads(proc.stdout)
        content = payload["content"] if isinstance(payload, dict) else None
        if not isinstance(content, str):
            raise ValueError("not a file")
        return base64.b64decode(content).decode("utf-8")
    except (ValueError, KeyError) as exc:
        # A directory, a symlink or a garbled response: fail closed rather than
        # crash before the red check is posted.
        raise GitHubError(
            f"reading {path} from {base_ref}: unexpected response ({exc})"
        ) from exc


def read_codeowners(slug: str, base_ref: str) -> str | None:
    """Fetch CODEOWNERS from the base branch, or ``None`` if the repo has none.

    Read from the base so a pull request cannot make its author an owner.
    """
    for path in CODEOWNERS_PATHS:
        text = read_config_text(slug, base_ref, path)
        if text is not None:
            return text
    return None


def team_members(org: str, team_slug: str) -> frozenset[str]:
    """Return the lower-cased logins of a team's members, including child teams.

    Needs a token that can read org membership. The default ``GITHUB_TOKEN``
    cannot, so the error propagates and the gate fails closed rather than
    treating the team as empty. A 403, and a 404 (GitHub hides a team the
    token cannot see), are a ``GitHubRefusalError``: the token will not grow
    read:org on a retry, so a consumer must treat it as a verdict, not a
    transient failure to retry (the approver retried both into its
    dead-letter queue).
    """
    try:
        members = _gh_list(f"orgs/{org}/teams/{team_slug}/members")
    except GitHubError as exc:
        if _team_unreadable(exc):
            raise GitHubRefusalError(
                f"cannot read the members of @{org}/{team_slug}: the approver "
                f"token cannot see that team (needs read:org; GitHub answers "
                f"404 when the token cannot see it and 403 when it refuses; {exc})"
            ) from exc
        raise
    return frozenset(
        m["login"].lower() for m in members if isinstance(m, dict) and m.get("login")
    )


class TeamMemberships:
    """Resolve and cache which named teams a login belongs to.

    Only teams a requirement names are fetched.
    """

    def __init__(self) -> None:
        self._cache: dict[str, frozenset[str]] = {}

    def members(self, handle: str) -> frozenset[str]:
        """Return the members of ``org/team`` (no leading ``@``)."""
        key = handle.lower()
        if key not in self._cache:
            org, team = handle.split("/", 1)
            self._cache[key] = team_members(org, team)
        return self._cache[key]

    def teams_of(self, login: str, handles: frozenset[str]) -> frozenset[str]:
        """Return the subset of ``handles`` (``org/team``) ``login`` belongs to."""
        return frozenset(h for h in handles if login.lower() in self.members(h))


def pull_reviews(slug: str, pr_number: int) -> list[dict]:
    """Return every review on a pull request."""
    return [
        r
        for r in _gh_list(f"repos/{slug}/pulls/{pr_number}/reviews")
        if isinstance(r, dict)
    ]


def pull_author(slug: str, pr_number: int) -> str | None:
    """Login of the user who opened the pull request, or ``None`` if absent."""
    data = gh_json([f"repos/{slug}/pulls/{pr_number}"])
    user = (data or {}).get("user") if isinstance(data, dict) else None
    return (user or {}).get("login")


def repo_role(slug: str, login: str) -> str | None:
    """Return ``login``'s base permission (``admin``, ``write``, ``read``, ``none``).

    Uses the legacy ``permission`` field rather than ``role_name``, because it
    folds ``maintain``, ``triage`` and custom roles into their base role.
    Returns ``None`` when GitHub reports no permission.
    """
    data = gh_json([f"repos/{slug}/collaborators/{login}/permission"])
    return data.get("permission") if isinstance(data, dict) else None


# Built-in repository roles, strongest first, keyed by the ``user.permissions``
# flag GitHub sets for them on the collaborator-permission endpoint.
_ROLE_BY_PERMISSION = (
    ("admin", "admin"),
    ("maintain", "maintain"),
    ("push", "write"),
    ("triage", "triage"),
    ("pull", "read"),
)
BUILT_IN_ROLES = frozenset(role for _, role in _ROLE_BY_PERMISSION)


def effective_role(data: object) -> str | None:
    """The built-in role a collaborator-permission response grants.

    ``role_name`` for a built-in role. A custom role's name says nothing about
    what it grants (one based on Maintain is still called by its own name), so for
    it the strongest flag set in ``user.permissions`` decides, which GitHub
    computes from the custom role's base. ``None`` when neither is readable.
    """
    if not isinstance(data, dict):
        return None
    role = data.get("role_name")
    role = role.lower() if isinstance(role, str) and role else None
    if role in BUILT_IN_ROLES:
        return role
    user = data.get("user")
    perms = user.get("permissions") if isinstance(user, dict) else None
    if isinstance(perms, dict):
        for flag, built_in in _ROLE_BY_PERMISSION:
            if perms.get(flag) is True:
                return built_in
    return None


def repo_role_name(slug: str, login: str) -> str | None:
    """Return the built-in role ``login`` holds on the repository: ``admin``,
    ``maintain``, ``write``, ``triage`` or ``read`` (``effective_role``: a
    custom role counts as what it grants).

    Unlike :func:`repo_role`, ``maintain`` stays distinct from ``write``.
    Returns ``None`` when GitHub reports no role.
    """
    return effective_role(gh_json([f"repos/{slug}/collaborators/{login}/permission"]))


def _normalise_check_run(conclusion: str | None, status: str | None) -> str | None:
    if status != "completed":
        return PENDING
    if conclusion == SUCCESS:
        return SUCCESS
    return conclusion  # neutral, failure, cancelled, ...: all "not clean"


def signals_for(slug: str, sha: str, *, all_runs: bool = False) -> list[Signal]:
    """Return the check runs on ``sha``, with the app that posted it.

    By default GitHub lists only the most recent run of each check
    (``filter=latest``); ``all_runs`` asks for every run, so an earlier run
    that a re-run superseded is seen too. Each run carries its
    ``output.summary``.
    """
    path = f"repos/{slug}/commits/{sha}/check-runs"
    if all_runs:
        path += "?filter=all"
    # Without --slurp, --paginate concatenates one JSON object per page, which
    # is invalid JSON past the first page.
    data = gh_json([path, "--paginate", "--slurp"])
    pages = data if isinstance(data, list) else [data]
    runs: list[dict] = []
    for page in pages:
        if isinstance(page, dict):
            runs.extend(page.get("check_runs") or [])
    out: list[Signal] = []
    for run in runs:
        app = run.get("app") or {}
        out.append(
            Signal(
                app_slug=app.get("slug"),
                name=run.get("name", ""),
                conclusion=_normalise_check_run(
                    run.get("conclusion"), run.get("status")
                ),
                completed_at=run.get("completed_at"),
                started_at=run.get("started_at"),
                app_id=app.get("id") if isinstance(app.get("id"), int) else None,
                summary=((run.get("output") or {}).get("summary") or None),
            )
        )
    return out


def review_signals(slug: str, sha: str) -> list[Signal]:
    """The check runs to judge ``sha``'s review on.

    GitHub's default listing holds only each check's latest run. When that run
    is one Bugbot cancelled before reviewing (no review), every run is read
    instead, so the review before it is the one that counts.
    """
    from .gate import is_no_review  # gate imports nothing from here

    signals = signals_for(slug, sha)
    if any(is_no_review(s) for s in signals):
        signals = signals_for(slug, sha, all_runs=True)
    return signals


# The "list pull request files" endpoint silently truncates at this many files.
# Fail closed at the cap so a sensitive path cannot hide behind padding files.
_FILES_API_CAP = 3000

# The policy (`_enforce`) and the approver's trust-root floor both need the
# file list of the same pull request in the same run; read it once. Short-lived
# on purpose, and a refusal or failure is never cached.
_CHANGED_PATHS_TTL_SECONDS = 120
_changed_paths_cache: dict[tuple[str, int], tuple[float, list[str]]] = {}


def changed_paths(slug: str, pr_number: int, *, fresh: bool = False) -> list[str]:
    """Return the paths a pull request changes, for risk tiering.

    An unreadable, truncated or malformed response fails closed rather than
    returning a short list that would tier too low. Renames return both the new
    and the previous name, so renaming a sensitive file does not escape the tier.
    Memoised for ``_CHANGED_PATHS_TTL_SECONDS`` per (repo, number); ``fresh``
    reads GitHub regardless. The list can change without the head moving: it
    is measured from where the branch meets the base, which a base that gains
    one of the branch's commits moves.
    """
    key = (slug, pr_number)
    cached = None if fresh else _changed_paths_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _CHANGED_PATHS_TTL_SECONDS:
        return list(cached[1])
    paths = _read_changed_paths(slug, pr_number)
    _changed_paths_cache[key] = (time.monotonic(), list(paths))
    return paths


def _read_changed_paths(slug: str, pr_number: int) -> list[str]:
    data = gh_json([f"repos/{slug}/pulls/{pr_number}/files", "--paginate", "--slurp"])
    if not isinstance(data, list):
        raise GitHubError(
            f"unexpected response listing files for {slug}#{pr_number}: "
            f"expected a list of pages, got {type(data).__name__}"
        )
    paths: list[str] = []
    for page in data:
        if not isinstance(page, list):
            raise GitHubError(
                f"unexpected page shape listing files for {slug}#{pr_number}: "
                f"got {type(page).__name__}"
            )
        for f in page:
            if not isinstance(f, dict):
                continue
            if "filename" in f:
                paths.append(f["filename"])
            if f.get("previous_filename"):
                paths.append(f["previous_filename"])
    if len(paths) >= _FILES_API_CAP:
        raise GitHubRefusalError(
            f"{slug}#{pr_number} changes {len(paths)}+ files, at or past GitHub's "
            f"{_FILES_API_CAP}-file listing cap; the file list may be truncated, "
            f"so the risk tier cannot be trusted. Failing closed."
        )
    return paths


#: Review threads are read 100 to a GraphQL page, at most ``_MAX_THREAD_PAGES``
#: pages. A pull request past ``MAX_REVIEW_THREADS`` threads still reads as
#: truncated (``pageInfo.hasNextPage``), so the callers refuse as before.
_MAX_THREAD_PAGES = 10
MAX_REVIEW_THREADS = 100 * _MAX_THREAD_PAGES

REVIEW_THREADS_QUERY = """
query($owner:String!, $name:String!, $pr:Int!, $after:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) {
      author { login }
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          path
          resolvedBy { login }
          comments(first: 50) {
            pageInfo { hasNextPage }
            nodes { url author { login } originalCommit { oid } }
          }
        }
      }
    }
  }
}
"""


def review_threads(slug: str, pr_number: int) -> dict:
    """Fetch a pull request's review threads via GraphQL, as the raw payload.

    ``threads.parse_review_threads`` parses it. Pages are followed and merged
    into one payload, so a long review is read whole. ``pageInfo.hasNextPage``
    is True only when the page cap was reached with threads still unread, which
    lets a caller tell a truncated list from a complete one.
    """
    owner, name = slug.split("/", 1)
    return read_review_threads(
        lambda after: _review_threads_page(owner, name, pr_number, after),
        slug,
        pr_number,
    )


def read_review_threads(
    fetch: Callable[[str | None], dict], slug: str, pr_number: int
) -> dict:
    """Page through ``REVIEW_THREADS_QUERY`` with ``fetch(after) -> reply`` (the
    caller adds owner, name and number), as ``review_threads`` does over ``gh``.

    Raises ``GitHubError`` on any partial reply (``_read_thread_page``).
    """
    merged = fetch(None)
    merged_threads, page_info = _read_thread_page(merged, slug, pr_number)
    merged_nodes = list(merged_threads["nodes"])
    for _ in range(_MAX_THREAD_PAGES - 1):
        after = page_info.get("endCursor")
        if not page_info["hasNextPage"]:
            break
        if not after:
            raise GitHubError(
                f"GraphQL reply for {slug}#{pr_number} has more review threads "
                f"but no cursor to read them"
            )
        page = fetch(after)
        threads, page_info = _read_thread_page(page, slug, pr_number)
        seen = {n.get("id") for n in merged_nodes}
        merged_nodes += [n for n in threads["nodes"] if n.get("id") not in seen]
    merged_threads["nodes"] = merged_nodes
    merged_threads["pageInfo"] = page_info
    return merged


def _read_thread_page(page: dict, slug: str, pr_number: int) -> tuple[dict, dict]:
    """The ``reviewThreads`` object and its ``pageInfo`` of one reply, or refuse.

    The parser reads a reply with no pull request, no thread list or a null
    thread node as "no findings", so any reply that is partial (GraphQL
    ``errors``, a missing pull request or thread list, no usable ``pageInfo``,
    a node that is not an object) is a failed read: ``GitHubError``, which every
    caller fails closed on and which a rerun can fix.
    """
    where = f"GraphQL reply for {slug}#{pr_number}"
    if page.get("errors"):
        raise GitHubError(f"{where} carries errors: {page['errors']!r}"[:300])
    pr = _page_pull_request(page)
    threads = pr.get("reviewThreads") if pr else None
    if not isinstance(threads, dict):
        raise GitHubError(f"{where} has no reviewThreads list")
    info = threads.get("pageInfo")
    if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        raise GitHubError(f"{where} has no usable pageInfo")
    nodes = threads.get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise GitHubError(f"{where} has a missing or null thread node")
    return threads, info


def _page_pull_request(page: dict) -> dict | None:
    pr = (((page.get("data") or {}).get("repository") or {}).get("pullRequest")) or None
    return pr if isinstance(pr, dict) else None


def _review_threads_page(
    owner: str, name: str, pr_number: int, after: str | None
) -> dict:
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={REVIEW_THREADS_QUERY}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"pr={pr_number}",
    ]
    if after:
        cmd += ["-f", f"after={after}"]
    proc = _run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GitHubError(f"gh api graphql failed: {proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout or "null")
    except json.JSONDecodeError as exc:
        raise GitHubError(f"gh api graphql returned non-JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise GitHubError("GraphQL payload is not a JSON object.")
    return data


def post_check_run(
    slug: str,
    head_sha: str,
    name: str,
    status: str,
    conclusion: str | None,
    title: str,
    summary: str,
    *,
    external_id: str | None = None,
) -> int | None:
    """Post the gate's verdict as a check run on ``head_sha``; return its id.

    ``None`` when the reply carries no id (the run was still created).

    A run triggered by a reviewer's ``check_run`` does not update the pull
    request's own job status, but a check run on the head SHA does, so this is
    what lets the gate turn green once the review lands. ``status`` is
    ``completed`` (with a ``conclusion``) or ``in_progress``. Needs
    ``checks: write``.
    """
    args = [
        "--method",
        "POST",
        f"repos/{slug}/check-runs",
        "-f",
        f"name={name}",
        "-f",
        f"head_sha={head_sha}",
        "-f",
        f"status={status}",
        "-f",
        f"output[title]={title}",
        "-f",
        f"output[summary]={summary[:60000]}",
    ]
    if external_id:
        args += ["-f", f"external_id={external_id}"]
    if conclusion is not None:
        args += ["-f", f"conclusion={conclusion}"]
    proc = _run(["gh", "api", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise GitHubError(
            f"gh api POST repos/{slug}/check-runs failed: {proc.stderr.strip()}"
        )
    try:
        created = json.loads(proc.stdout or "null")
    except json.JSONDecodeError:
        return None
    run_id = created.get("id") if isinstance(created, dict) else None
    return run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else None


def current_actor_login() -> str | None:
    """Return the authenticated login, or ``None`` when it cannot be read.

    ``GITHUB_TOKEN`` and App installation tokens fail ``/user``, so ``None`` is
    expected for them. Callers then match on ``user.type == "Bot"``.
    """
    try:
        data = gh_json(["user"])
    except GitHubError:
        return None
    return data.get("login") if isinstance(data, dict) else None


def list_issue_comments(slug: str, number: int) -> list[dict]:
    """Return every comment on pull request or issue ``number``."""
    return [
        c
        for c in _gh_list(f"repos/{slug}/issues/{number}/comments?per_page=100")
        if isinstance(c, dict)
    ]


def create_issue_comment(slug: str, number: int, body: str) -> None:
    """Post a comment on pull request or issue ``number``.

    Needs ``pull-requests: write``. The calling workflow never checks out the
    pull request's code, so this permission cannot be used to forge a verdict.
    """
    proc = _run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{slug}/issues/{number}/comments",
            "-f",
            f"body={body[:60000]}",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitHubError(
            f"gh api POST repos/{slug}/issues/{number}/comments failed: "
            f"{proc.stderr.strip()}"
        )


def update_issue_comment(slug: str, comment_id: int, body: str) -> None:
    """Edit an existing comment in place. Needs ``pull-requests: write``."""
    proc = _run(
        [
            "gh",
            "api",
            "--method",
            "PATCH",
            f"repos/{slug}/issues/comments/{comment_id}",
            "-f",
            f"body={body[:60000]}",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitHubError(
            f"gh api PATCH repos/{slug}/issues/comments/{comment_id} failed: "
            f"{proc.stderr.strip()}"
        )


# Markers meaning "this commit or pull request does not exist", as opposed to a
# failed read (rate limit, auth, 5xx). Matched against stderr only: the
# formatted error also embeds the SHA and number, which can contain "404" by
# chance. 422 is excluded because it is a generic validation failure.
_MISSING_COMMIT = ("404", "Not Found", "No commit found")


def _is_missing(exc: Exception) -> bool:
    message = str(exc)
    # gh_json formats "gh api <args> failed: <stderr>"; check only the stderr.
    # For an unrecognised shape, fall back to the whole message.
    _, _, stderr = message.partition(" failed: ")
    haystack = stderr if stderr else message
    return any(marker in haystack for marker in _MISSING_COMMIT)


# Markers meaning "this token may not read that", which no retry changes. A
# 403 that is throttling — a primary rate limit ("API rate limit exceeded"),
# a secondary one ("exceeded a secondary rate limit") or GitHub's older
# "abuse detection mechanism" wording — is the opposite: a retry is exactly
# what clears it, so it is never a refusal.
_FORBIDDEN = ("HTTP 403", "Resource not accessible", "Must have admin rights")
_THROTTLED = ("rate limit", "secondary rate", "abuse detection")


def _is_forbidden(exc: Exception) -> bool:
    message = str(exc)
    _, _, stderr = message.partition(" failed: ")
    haystack = stderr if stderr else message
    lowered = haystack.lower()
    if any(marker in lowered for marker in _THROTTLED):
        return False
    return any(marker in haystack for marker in _FORBIDDEN)


def _team_unreadable(exc: Exception) -> bool:
    """Whether reading a team's members will not change on a retry.

    A 403 that is not a rate limit is a refusal. A 404 is the same: GitHub
    hides a team the token cannot see. Only the stderr counts, so a ``404``
    in the request path is not one.
    """
    if _is_forbidden(exc):
        return True
    message = str(exc)
    _, _, stderr = message.partition(" failed: ")
    haystack = stderr if stderr else message
    if any(marker in haystack.lower() for marker in _THROTTLED):
        return False
    return "HTTP 404" in haystack or "Not Found" in haystack


def pull_detail(slug: str, pr_number: int) -> dict | None:
    """Return the raw pull request object, or ``None`` if it doesn't exist.

    Unlike ``pull_ref``, this keeps the full payload (for example ``draft``
    and ``created_at``).
    """
    try:
        data = gh_json([f"repos/{slug}/pulls/{pr_number}"])
    except GitHubError as exc:
        if _is_missing(exc):
            return None
        raise
    return data if isinstance(data, dict) else None


# --- Reads for carrying a clean review over an unchanged change (carry.py) ---

# Both lists are read whole, newest page first, PREVIOUS_HEADS_PAGE items a
# page (GitHub's most), at most PREVIOUS_HEADS_MAX_PAGES pages, then one small
# confirming read: two GraphQL calls for most pull requests, only when a
# carry is considered (Bugbot skipped the head). A second page matters for force-pushes that
# keep returning to the same few heads (``carry.MAX_CANDIDATES`` counts
# distinct heads); a longer list is not read, and nothing is carried (an
# unread head may hold a newer red review). 200 also stays below GitHub's
# 250-commit cap on a pull request's commit list, so a capped list is never
# taken for a whole one.
PREVIOUS_HEADS_PAGE = 100
PREVIOUS_HEADS_MAX_PAGES = 2
# ``@include`` leaves a finished list out of the next page's reply. On every
# page, ``headRefOid``, the base (``baseRefName``, ``baseRefOid``) and
# ``forcedNow`` (the whole force-push count, read without a cursor) show the
# pull request did not move meanwhile: cursors are positions, so a push
# between pages (even one that returns to the same head), a new base or a
# rewritten one would shift them and leave an earlier head unread. A base
# that merely moves on during a two-page read costs that read its carry.
_PREVIOUS_HEADS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!,
      $forced: Boolean!, $commits: Boolean!,
      $forcedBefore: String, $commitsBefore: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      headRefOid
      baseRefName
      baseRefOid
      forcedNow: timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {{
        filteredCount
      }}
      timelineItems(last: {PREVIOUS_HEADS_PAGE}, before: $forcedBefore,
                    itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) @include(if: $forced) {{
        filteredCount
        pageInfo {{ hasPreviousPage startCursor }}
        nodes {{ ... on HeadRefForcePushedEvent {{ beforeCommit {{ oid }} }} }}
      }}
      commits(last: {PREVIOUS_HEADS_PAGE}, before: $commitsBefore) @include(if: $commits) {{
        totalCount
        pageInfo {{ hasPreviousPage startCursor }}
        nodes {{ commit {{ oid }} }}
      }}
    }}
  }}
}}
"""
PREVIOUS_HEADS_QUERY = _PREVIOUS_HEADS_QUERY

# (connection, the query's include flag, its cursor variable, its count, the
# node's commit field, whether the count is of the items before the cursor).
# A filtered timeline's ``totalCount`` counts EVERY timeline item (comments,
# labels, ...); the force-pushes alone are ``filteredCount``, which counts
# those before the page's cursor (all of them on the first page). A commits
# ``totalCount`` is the whole list on every page.
_HEAD_LISTS = (
    ("timelineItems", "forced", "forcedBefore", "filteredCount", "beforeCommit", True),
    ("commits", "commits", "commitsBefore", "totalCount", "commit", False),
)
_OID = re.compile(r"[0-9a-fA-F]{40}")


def previous_heads(slug: str, number: int, head: str) -> list[str]:
    """``number``'s earlier heads, newest first: what each force-push replaced,
    alternating with the pull request's own commits (a merge of the base keeps
    the earlier head as a parent)."""
    owner, name = slug.split("/", 1)

    def fetch(variables: dict) -> object:
        args = ["graphql", "-f", f"query={_PREVIOUS_HEADS_QUERY}"]
        # Strings with -f (an all-digit owner stays a string), the number and
        # the include flags with -F (typed); an unset cursor is left out.
        args += ["-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"]
        for key, value in variables.items():
            if isinstance(value, bool):
                args += ["-F", f"{key}={'true' if value else 'false'}"]
            elif value is not None:
                args += ["-f", f"{key}={value}"]
        return gh_json(args)

    heads = read_previous_heads(fetch, head)
    if heads is None:
        raise GitHubError(f"{slug}#{number}: no pull request in the GraphQL reply")
    return heads


def read_previous_heads(fetch: Callable[[dict], object], head: str) -> list[str] | None:
    """Page through ``PREVIOUS_HEADS_QUERY`` with ``fetch(variables) -> reply``
    (the caller adds owner, name and number) until both lists are whole.

    The earlier heads, newest first, or None when a reply names no pull
    request. Raises ``GitHubError`` when either list cannot be read whole:
    longer than the page limit, a malformed page or node, a count that
    changes while it is read or that the pages do not add up to exactly, a
    commit listed twice, or a pull request whose head, base or force-push
    count moves before the read is confirmed (one more, small call after the
    last page). An incomplete list proves nothing.
    """
    variables: dict = {"forced": True, "commits": True}
    oids: dict[str, list[str]] = {spec[0]: [] for spec in _HEAD_LISTS}
    totals: dict[str, int] = {}
    base: tuple = ()
    pushes = 0
    for page_number in range(PREVIOUS_HEADS_MAX_PAGES):
        pull = _pull_of(fetch(dict(variables)))
        if pull is None:
            if page_number:
                # Gone in the middle of the read: what was read is not whole.
                raise GitHubError("earlier heads: the pull request vanished mid-read")
            return None
        if page_number == 0:
            base, pushes = _steady_first(pull, head)
        else:
            _steady_still(pull, head, base, pushes)
        for key, flag, cursor, count, field, before_cursor in _HEAD_LISTS:
            if not variables[flag]:
                continue
            conn = pull.get(key)
            page = conn.get("nodes") if isinstance(conn, dict) else None
            info = conn.get("pageInfo") if isinstance(conn, dict) else None
            total = conn.get(count) if isinstance(conn, dict) else None
            if not isinstance(page, list) or not isinstance(info, dict):
                raise GitHubError(f"earlier heads: {key} unreadable")
            if not isinstance(total, int) or isinstance(total, bool):
                raise GitHubError(f"earlier heads: {key} incomplete ({total!r})")
            limit = PREVIOUS_HEADS_MAX_PAGES * PREVIOUS_HEADS_PAGE
            if len(page) > PREVIOUS_HEADS_PAGE or total > limit:
                raise GitHubError(
                    f"earlier heads: {key} longer than {limit} ({total}); "
                    "not all read"
                )
            read = len(oids[key])
            if before_cursor and not read and total != pushes:
                # The first page's own count must be the whole one, read in
                # the same reply (a force-push between the two would leave
                # the newest replaced head unread).
                raise GitHubError(
                    f"earlier heads: {key} changed while it was read "
                    f"({total} where {pushes} force-pushes were counted)"
                )
            totals.setdefault(key, total)
            # The first page's count is the whole list; every later page must
            # agree with it (a push or a rewrite meanwhile: read again later).
            expected = totals[key] - (read if before_cursor else 0)
            if total != expected:
                raise GitHubError(
                    f"earlier heads: {key} changed while it was read "
                    f"({total} where {expected} was expected)"
                )
            # A page is oldest first; an older page goes in front.
            oids[key] = [_node_oid(n, field, key) for n in page] + oids[key]
            more = info.get("hasPreviousPage")
            if more is True:
                before = info.get("startCursor")
                if not page or not isinstance(before, str) or not before:
                    raise GitHubError(f"earlier heads: {key} has no cursor")
                variables[cursor] = before
                continue
            if more is not False:
                raise GitHubError(f"earlier heads: {key} unreadable")
            variables[flag] = False
            variables.pop(cursor, None)
            if len(oids[key]) != totals[key]:
                raise GitHubError(
                    f"earlier heads: {key} incomplete "
                    f"({len(oids[key])} of {totals[key]} read)"
                )
            if not before_cursor and len(set(oids[key])) != len(oids[key]):
                raise GitHubError(f"earlier heads: {key} lists a commit twice")
            if not before_cursor and head.lower() not in oids[key]:
                # A pull request's commits always hold its head: lists read
                # after a force-push elsewhere in the same reply do not.
                raise GitHubError(f"earlier heads: {key} do not hold the head")
        if not variables["forced"] and not variables["commits"]:
            # Read again with both lists left out: a push or a base move that
            # landed while a reply resolved (after its head, base and count,
            # but before its lists) shows now; otherwise every list was read
            # while the pull request stood still.
            again = _pull_of(fetch(dict(variables)))
            if again is None:
                raise GitHubError("earlier heads: the pull request vanished mid-read")
            _steady_still(again, head, base, pushes)
            return _earlier_heads(oids["timelineItems"], oids["commits"], head)
    unread = [spec[0] for spec in _HEAD_LISTS if variables[spec[1]]]
    raise GitHubError(
        f"earlier heads: {', '.join(unread)} longer than "
        f"{PREVIOUS_HEADS_MAX_PAGES * PREVIOUS_HEADS_PAGE} "
        f"({', '.join(str(totals.get(k)) for k in unread)}); not all read"
    )


def _steady_first(pull: dict, head: str) -> tuple[tuple, int]:
    """The first reply's base and whole force-push count, after checking it
    is about ``head``."""
    _same_head(pull, head)
    base = (pull.get("baseRefName"), pull.get("baseRefOid"))
    if not all(isinstance(part, str) and part for part in base):
        raise GitHubError(f"earlier heads: base unreadable ({base!r})")
    return base, _push_count(pull)


def _steady_still(pull: dict, head: str, base: tuple, pushes: int) -> None:
    """A later reply must show the pull request as the first one did."""
    _same_head(pull, head)
    seen = (pull.get("baseRefName"), pull.get("baseRefOid"))
    if seen != base:
        raise GitHubError(
            f"earlier heads: the base changed while it was read ({base!r}, then {seen!r})"
        )
    now = _push_count(pull)
    if now != pushes:
        raise GitHubError(
            f"earlier heads: force-pushed while it was read ({pushes}, then {now})"
        )


def _same_head(pull: dict, head: str) -> None:
    moved = pull.get("headRefOid")
    if not isinstance(moved, str) or moved.lower() != head.lower():
        raise GitHubError(
            f"earlier heads: the pull request's head is {moved!r} while "
            f"reading {head[:12]}'s"
        )


def _push_count(pull: dict) -> int:
    counted = pull.get("forcedNow")
    now = counted.get("filteredCount") if isinstance(counted, dict) else None
    if not isinstance(now, int) or isinstance(now, bool):
        raise GitHubError(f"earlier heads: force-push count unreadable ({now!r})")
    return now


def _node_oid(node: object, field: str, key: str) -> str:
    """The commit oid of one node, lowercased; a node without one raises
    (it would be an earlier head left unread)."""
    commit = node.get(field) if isinstance(node, dict) else None
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not _OID.fullmatch(oid):
        raise GitHubError(f"earlier heads: a {key} entry names no commit")
    return oid.lower()


def _pull_of(data: object) -> dict | None:
    """The reply's pull request; None when the reply names none."""
    node: object = data
    for key in ("data", "repository", "pullRequest"):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else None


def _earlier_heads(forced: list[str], commits: list[str], head: str) -> list[str]:
    """Both lists of oids (oldest first, as GitHub pages them) as earlier
    heads, newest first."""

    # Alternate the two, newest first: a reader that stops early still sees
    # the newest heads of both kinds (a rebase's and a merge's).
    def earlier(shas: list) -> list[str]:
        return [
            str(x or "").lower()
            for x in reversed(shas)
            if str(x or "").lower() != head.lower()
        ]

    newest = itertools.zip_longest(earlier(forced), earlier(commits))
    mixed = [sha for pair in newest for sha in pair if sha is not None]
    out: list[str] = []
    for sha in mixed:
        sha = str(sha or "").lower()
        if sha and sha != head.lower() and sha not in out:
            out.append(sha)
    return out


def bugbot_run_pulls(slug: str, sha: str) -> list[frozenset[int]]:
    """The ``pull_requests`` numbers of every Cursor Bugbot run on ``sha``."""
    from .reviewers import REVIEWERS

    reviewer = REVIEWERS["bugbot"]
    name = urllib.parse.quote(reviewer.check_name, safe="")
    pages = gh_json(
        [
            f"repos/{slug}/commits/{urllib.parse.quote(sha, safe='')}/check-runs"
            f"?check_name={name}&filter=all&per_page=100",
            "--paginate",
            "--slurp",
        ]
    )
    return run_pulls_from(pages, reviewer)


def run_pulls_from(pages: object, reviewer) -> list[frozenset[int]]:
    """``bugbot_run_pulls`` from check-run list pages; a malformed page raises."""
    out: list[frozenset[int]] = []
    for page in pages if isinstance(pages, list) else [pages]:
        runs = page.get("check_runs") if isinstance(page, dict) else None
        if not isinstance(runs, list):
            raise GitHubError("check runs: unexpected response")
        for run in runs:
            if not isinstance(run, dict):
                raise GitHubError("check runs: unexpected entry")
            app = run.get("app") or {}
            if (
                app.get("slug") != reviewer.app_slug
                or run.get("name") != reviewer.check_name
            ):
                continue
            out.append(
                frozenset(
                    p["number"]
                    for p in (run.get("pull_requests") or [])
                    if isinstance(p, dict) and isinstance(p.get("number"), int)
                )
            )
    return out


# Bugbot marks its pull request reviews; a clean one says so in this line.
BUGBOT_REVIEW_MARK = "<!-- BUGBOT_REVIEW -->"
BUGBOT_CLEAN_REVIEW = "Bugbot reviewed your changes and found no new issues"
# A clean local /review-bugbot run Bugbot reused instead of reviewing.
BUGBOT_CLEAN_LOCAL_REVIEW = re.compile(
    r"^Current version of PR was reviewed by /review-bugbot on [^\n]*\. "
    r"It flagged 0 findings\.$",
    re.M,
)


def bugbot_reviews_from(pages: object, reviewer) -> list[tuple[str, bool]]:
    """``(submitted_at, clean)`` of each marked Bugbot review in
    ``pulls/{n}/reviews`` pages. Anything but the clean line (findings, or a
    findings review Bugbot later marked stale) is not clean; a malformed page
    or a marked review without a time raises."""
    out: list[tuple[str, bool]] = []
    if not isinstance(pages, list):
        raise GitHubError("pull reviews: unexpected response")
    for page in pages:
        if not isinstance(page, list):
            raise GitHubError("pull reviews: unexpected response")
        for review in page:
            if not isinstance(review, dict):
                raise GitHubError("pull reviews: unexpected entry")
            user = review.get("user") or {}
            body = review.get("body")
            if user.get("login") != reviewer.thread_login or not isinstance(body, str):
                continue
            if BUGBOT_REVIEW_MARK not in body:
                continue
            at = review.get("submitted_at")
            if not isinstance(at, str) or not at:
                raise GitHubError("pull reviews: a Bugbot review without a time")
            out.append(
                (
                    at,
                    (
                        BUGBOT_CLEAN_REVIEW in body
                        or bool(BUGBOT_CLEAN_LOCAL_REVIEW.search(body))
                    )
                    and "BUGBOT_REVIEW_STALE" not in body,
                )
            )
    return out


def bugbot_pull_reviews(slug: str, number: int) -> list[tuple[str, bool]]:
    """``bugbot_reviews_from`` over every page of ``number``'s reviews."""
    from .reviewers import REVIEWERS

    pages = gh_json(
        [f"repos/{slug}/pulls/{number}/reviews?per_page=100", "--paginate", "--slurp"]
    )
    return bugbot_reviews_from(pages, REVIEWERS["bugbot"])


def carry_reads(slug: str):
    """``carry.Reads`` backed by these ``gh`` reads."""
    from .carry import Reads  # carry imports gate, which imports nothing here

    return Reads(
        signals=lambda sha: signals_for(slug, sha, all_runs=True),
        previous_heads=lambda number, head: previous_heads(slug, number, head),
        run_pulls=lambda sha: bugbot_run_pulls(slug, sha),
        pull_reviews=lambda number: bugbot_pull_reviews(slug, number),
        last_base_change=lambda number: last_base_change(slug, number),
    )


_BASE_CHANGE_DETAIL_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      timelineItems(last: 100, itemTypes: [BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT, AUTOMATIC_BASE_CHANGE_FAILED_EVENT, BASE_REF_FORCE_PUSHED_EVENT]) {
        pageInfo { hasPreviousPage }
        nodes {
          __typename
          ... on BaseRefChangedEvent { createdAt previousRefName currentRefName }
          ... on AutomaticBaseChangeSucceededEvent { createdAt oldBase newBase }
          ... on AutomaticBaseChangeFailedEvent { createdAt }
          ... on BaseRefForcePushedEvent { createdAt }
        }
      }
    }
  }
}
"""


def last_base_change_detail(slug: str, number: int):
    """Latest base-change event with ``(created_at, old_base_ref, new_base_ref, previous_change_at)``.

    Fails closed (returns ``None``) if the timeline is truncated past 100 base
    events, if the latest base event is a base force-push or failed automatic
    change (not a retarget), or if two base events share the latest timestamp.
    """
    from .carry import BaseChangeDetail

    owner, name = slug.split("/", 1)
    data = gh_json(
        [
            "graphql",
            "-f",
            f"query={_BASE_CHANGE_DETAIL_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
    )
    pr = _pull_of(data)
    timeline = (pr or {}).get("timelineItems") or {}
    if (timeline.get("pageInfo") or {}).get("hasPreviousPage"):
        return None
    nodes = timeline.get("nodes")
    if not isinstance(nodes, list):
        return None
    events: list[tuple[str, str | None, str | None]] = []
    for n in nodes:
        if not isinstance(n, dict):
            return None
        at = n.get("createdAt")
        if not isinstance(at, str) or not at:
            return None
        kind = n.get("__typename")
        if kind == "BaseRefChangedEvent":
            old_b, new_b = n.get("previousRefName"), n.get("currentRefName")
            if not (isinstance(old_b, str) and isinstance(new_b, str)):
                return None
            events.append((at, old_b, new_b))
        elif kind == "AutomaticBaseChangeSucceededEvent":
            old_b, new_b = n.get("oldBase"), n.get("newBase")
            if not (isinstance(old_b, str) and isinstance(new_b, str)):
                return None
            events.append((at, old_b, new_b))
        elif kind in ("AutomaticBaseChangeFailedEvent", "BaseRefForcePushedEvent"):
            events.append((at, None, None))
        else:
            return None
    if not events:
        return None
    events.sort(key=lambda e: e[0])
    latest_at, old_ref, new_ref = events[-1]
    if old_ref is None or new_ref is None:
        return None
    earlier = [at for at, _, _ in events[:-1]]
    if any(at == latest_at for at in earlier):
        return None
    previous_at = earlier[-1] if earlier else None
    return BaseChangeDetail(latest_at, old_ref, new_ref, previous_at)


def merged_parent_pulls(slug: str, old_base_ref: str) -> list:
    """Closed, merged PRs in ``slug`` whose head branch was ``old_base_ref``.

    Reads a single bounded page (``per_page=100``, sorted by ``updated`` desc)
    so reused branch names cannot burn the gate timeout, and raises
    ``GitHubError`` if the page is full (potentially truncated) or malformed so
    ambiguity is never hidden.
    """
    from .carry import MergedParent

    owner = slug.partition("/")[0]
    head = urllib.parse.quote(f"{owner}:{old_base_ref}", safe="")
    page_size = 100
    data = gh_json(
        [
            f"repos/{slug}/pulls?state=closed&head={head}"
            f"&sort=updated&direction=desc&per_page={page_size}"
        ]
    )
    if not isinstance(data, list):
        raise GitHubError("merged parent pulls: unexpected response")
    if len(data) >= page_size:
        raise GitHubError(
            f"merged parent pulls: capped at {page_size} closed PRs for {old_base_ref}"
        )
    out: list[MergedParent] = []
    for p in data:
        if not isinstance(p, dict):
            raise GitHubError("merged parent pulls: unexpected entry")
        merged_at = p.get("merged_at")
        if not merged_at:
            continue
        head_sha = (p.get("head") or {}).get("sha")
        landed = landing_branch(p)
        num = p.get("number")
        if not (
            isinstance(num, int)
            and isinstance(head_sha, str)
            and head_sha
            and landed
            and isinstance(merged_at, str)
        ):
            raise GitHubError("merged parent pulls: incomplete merged PR entry")
        out.append(MergedParent(num, head_sha, landed, merged_at))
    return out


def compare_files(
    slug: str, base_sha: str, head_sha: str
) -> tuple[str, list[dict]] | None:
    """``(status, files)`` from ``compare/{base}...{head}``, or None on 404."""
    path = f"repos/{slug}/compare/{base_sha}...{head_sha}"
    try:
        data = gh_json([path])
    except GitHubError as exc:
        if _is_missing(exc):
            return None
        raise
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise GitHubError(f"{path}: unexpected response")
    files = data.get("files")
    if not isinstance(files, list):
        return None
    return data["status"], [f for f in files if isinstance(f, dict)]


def comparison_from(data: object):
    """A ``compare`` reply as ``carry.Comparison``. Raises ``GitHubError`` on
    anything but a whole reply (every file an object, a merge base): a diff
    read in part proves nothing."""
    from .carry import Comparison

    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise GitHubError("compare: unexpected reply")
    files = data.get("files")
    base = (data.get("merge_base_commit") or {}).get("sha")
    if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
        raise GitHubError("compare: a reply without its files")
    if not isinstance(base, str) or not _SHA40.match(base.lower()):
        raise GitHubError("compare: a reply without its merge base")
    return Comparison(files, base.lower())


def comparison(slug: str, base: str, head: str):
    """``compare/{base}...{head}`` as ``carry.Comparison``, or None on 404.
    ``base`` may be a branch name (quoted: it can hold a slash)."""
    b = urllib.parse.quote(base, safe="")
    h = urllib.parse.quote(head, safe="")
    try:
        data = gh_json([f"repos/{slug}/compare/{b}...{h}"])
    except GitHubError as exc:
        if _is_missing(exc):
            return None
        raise
    return comparison_from(data)


def tree_entries_query(paths: list[str]) -> str:
    """The GraphQL query for the blob and mode of each of ``paths`` in one
    commit (variables ``owner``, ``name``, ``oid``)."""
    fields = " ".join(
        f"f{i}: file(path: {json.dumps(path)}) {{ oid mode }}"
        for i, path in enumerate(paths)
    )
    return (
        "query($owner: String!, $name: String!, $oid: GitObjectID!) "
        "{ repository(owner: $owner, name: $name) "
        f"{{ object(oid: $oid) {{ ... on Commit {{ {fields} }} }} }} }}"
    )


def tree_entries_from(data: object, paths: list[str]) -> dict[str, tuple[str, int]]:
    """``tree_entries_query``'s reply as ``{path: (blob oid, mode)}``. Raises
    ``GitHubError`` on errors or a missing entry: each path is one the commit
    must have."""
    if isinstance(data, dict) and data.get("errors"):
        raise GitHubError("tree entries: GraphQL errors")
    node: object = data
    for key in ("data", "repository", "object"):
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, dict):
        raise GitHubError("tree entries: no commit in the reply")
    found: dict[str, tuple[str, int]] = {}
    for i, path in enumerate(paths):
        entry = node.get(f"f{i}")
        oid = entry.get("oid") if isinstance(entry, dict) else None
        mode = entry.get("mode") if isinstance(entry, dict) else None
        if not isinstance(oid, str) or not isinstance(mode, int):
            raise GitHubError(f"tree entries: no entry for {path!r}")
        found[path] = (oid.lower(), mode)
    return found


def tree_entries(slug: str, sha: str, paths: list[str]) -> dict[str, tuple[str, int]]:
    """The blob and mode of each of ``paths`` in commit ``sha``."""
    if not paths:
        return {}
    owner, name = slug.split("/", 1)
    data = gh_json(
        [
            "graphql",
            "-f",
            f"query={tree_entries_query(paths)}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-f",
            f"oid={sha}",
        ]
    )
    return tree_entries_from(data, paths)


def base_push_reads(slug: str, carry=None):
    """``carry.BasePushReads`` backed by these ``gh`` reads (``carry``: the
    ``carry.Reads`` to share with an earlier carry, or fresh ones)."""
    from .carry import BasePushReads

    return BasePushReads(
        carry=carry if carry is not None else carry_reads(slug),
        base_changes=lambda n: base_changes(slug, n),
        branch_activity=lambda ref: branch_activity(slug, ref),
        compare=lambda base, head: comparison(slug, base, head),
        tree_entries=lambda sha, paths: tree_entries(slug, sha, paths),
    )


def retarget_reads(slug: str):
    """``carry.RetargetReads`` backed by these ``gh`` reads."""
    from .carry import RetargetReads

    return RetargetReads(
        carry=carry_reads(slug),
        last_base_change_detail=lambda n: last_base_change_detail(slug, n),
        merged_parent_pulls=lambda old_ref: merged_parent_pulls(slug, old_ref),
        compare=lambda base_sha, head_sha: compare_files(slug, base_sha, head_sha),
    )


def bugbot_clean_review_on_head(
    slug: str, number: int, head_sha: str, not_before: str
) -> bool:
    """True if ``cursor[bot]`` posted a clean marked PR review on ``head_sha``
    strictly after ``not_before``, and no marked ``cursor[bot]`` review on
    ``head_sha`` reported findings or an unknown result."""
    from .reviewers import REVIEWERS

    reviewer = REVIEWERS["bugbot"]
    reviews = pull_reviews(slug, number)
    target = head_sha.lower()
    matched_clean = False
    for review in reviews:
        user = review.get("user") or {}
        body = review.get("body")
        if user.get("login") != reviewer.thread_login or not isinstance(body, str):
            continue
        if BUGBOT_REVIEW_MARK not in body:
            continue
        if str(review.get("commit_id") or "").lower() != target:
            continue
        is_clean_review = (
            BUGBOT_CLEAN_REVIEW in body or bool(BUGBOT_CLEAN_LOCAL_REVIEW.search(body))
        ) and "BUGBOT_REVIEW_STALE" not in body
        if not is_clean_review:
            # Any marked non-clean/findings review on this head vetoes clean
            # PR-bound attribution (sticky-findings invariant).
            return False
        at = review.get("submitted_at")
        if isinstance(at, str) and at > not_before:
            matched_clean = True
    return matched_clean
