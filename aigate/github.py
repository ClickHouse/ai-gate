"""GitHub I/O for the gate, through the ``gh`` CLI.

Every GitHub call goes through here, so the decision modules (``gate``,
``escalation``, ``ledger``, ``tiers``) stay free of I/O. In Actions, ``gh``
authenticates with ``GITHUB_TOKEN``.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass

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


# Every gh call gets a timeout, so a hung gh fails this run instead of hanging
# the required workflow until the job times out.
GH_TIMEOUT_SECONDS = 60


# How many GitHub calls this process made, by budget: REST (the installation's
# shared hourly budget), the Search API (its own, much smaller one) and
# GraphQL (points). Every `gh` call goes through ``_run``, so this is exact.
_calls = {"rest": 0, "search": 0, "graphql": 0}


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


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    _calls[_classify(cmd)] += 1
    try:
        return subprocess.run(cmd, timeout=GH_TIMEOUT_SECONDS, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise GitHubError(
            f"{' '.join(cmd[:3])} timed out after {GH_TIMEOUT_SECONDS}s"
        ) from exc


def gh_json(args: list[str]) -> object:
    """Run ``gh api <args>`` and parse stdout as JSON."""
    proc = _run(
        ["gh", "api", *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitHubError(f"gh api {' '.join(args)} failed: {proc.stderr.strip()}")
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
        )

    check_run = event.get("check_run")
    if isinstance(check_run, dict):
        prs = check_run.get("pull_requests") or []
        if prs:
            # A check run's pull request entries are abbreviated and carry no
            # stack: where the pull request lands is read from the pull
            # request itself, as for every other trigger.
            p = prs[0]
            landed = pull_ref(slug, p["number"]).base_ref
            return PullRef(p["number"], p["head"]["sha"], landed)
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
                out.append(PullRef(p["number"], head, base, p.get("created_at")))
    return out


# More candidates than this from the commit search fails closed rather than
# reading every one.
_MAX_SHARED_HEAD_CANDIDATES = 20
# GitHub's pull request commits endpoint lists at most this many commits.
_PULL_COMMITS_CAP = 250
# How long a shared-commit answer is reused while the gate polls.
_SHARED_COMMIT_TTL_SECONDS = 120
_shared_commit_cache: dict[tuple[str, str, int], tuple[float, list[int]]] = {}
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


def other_pulls_containing(slug: str, sha: str, number: int) -> list[int]:
    """Return every other pull request, open or closed, that contains ``sha``.

    A check run belongs to a commit, and a clean review leaves nothing on the
    pull request it reviewed. Bugbot reviews a pull request's head, so any
    pull request that ever had ``sha`` as its head still contains it, even
    after later pushes; one stacked on top of this branch does not.
    ``commits/{sha}/pulls`` lists open and merged pull requests; the commit
    search also finds closed ones. The search must list ``number`` itself,
    which shows the token can see pull requests and the index has caught up.
    """
    key = (slug, sha, number)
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
    if data.get("incomplete_results") or data.get("total_count", 0) > len(items):
        raise GitHubError(f"searching for pull requests on {sha}: incomplete results")
    hits = {int(i["number"]) for i in items if isinstance(i, dict) and "number" in i}
    if number not in hits:
        raise NotIndexedYetError(
            f"the commit search does not list #{number} for {sha[:8]} yet"
        )
    candidates = (hits | associated) - found - {number}
    if len(candidates) > _MAX_SHARED_HEAD_CANDIDATES:
        raise GitHubError(
            f"{len(candidates)} pull requests mention {sha}; too many to check"
        )
    # A search hit may only mention the SHA in text; confirm it contains it.
    for n in sorted(candidates):
        commits = _gh_list(f"repos/{slug}/pulls/{n}/commits?per_page=100")
        if len(commits) >= _PULL_COMMITS_CAP:
            raise GitHubError(f"#{n} has too many commits to check for {sha[:8]}")
        if any(isinstance(c, dict) and c.get("sha") == sha for c in commits):
            found.add(n)
            reasons.setdefault(n, CONTAINS)
    found.discard(number)
    result = sorted(found)
    _shared_commit_cache[key] = (time.monotonic(), result)
    _shared_commit_reasons[key] = {n: reasons.get(n, CONTAINS) for n in result}
    return result


# Timeline events that change a pull request's base branch. A person's
# retarget is ``base_ref_changed``; GitHub's own (a native stack's next pull
# request when the one below merges, or the base branch deleted after a merge)
# is ``automatic_base_change_succeeded``, and a failed attempt is counted too.
# Each can change the diff under review without a push, so a review from
# before it is of another change.
BASE_CHANGE_EVENTS = frozenset(
    {
        "base_ref_changed",
        "automatic_base_change_succeeded",
        "automatic_base_change_failed",
    }
)


def last_base_change(slug: str, number: int) -> str | None:
    """Return when ``number``'s base branch was last changed, or ``None``."""
    pages = gh_json([f"repos/{slug}/issues/{number}/timeline", "--paginate", "--slurp"])
    latest: str | None = None
    for page in pages if isinstance(pages, list) else []:
        for event in page if isinstance(page, list) else []:
            if isinstance(event, dict) and event.get("event") in BASE_CHANGE_EVENTS:
                at = event.get("created_at")
                if isinstance(at, str) and (latest is None or at > latest):
                    latest = at
    return latest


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
    treating the team as empty. A 403 is a ``GitHubRefusalError``: the token
    will not grow read:org on a retry, so a consumer must treat it as a
    verdict, not a transient failure to retry (the approver once retried it
    five times into its dead-letter queue).
    """
    try:
        members = _gh_list(f"orgs/{org}/teams/{team_slug}/members")
    except GitHubError as exc:
        if _is_forbidden(exc):
            raise GitHubRefusalError(
                f"cannot read the members of @{org}/{team_slug}: the token cannot "
                f"read organisation membership (needs read:org; {exc})"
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


def changed_paths(slug: str, pr_number: int) -> list[str]:
    """Return the paths a pull request changes, for risk tiering.

    An unreadable, truncated or malformed response fails closed rather than
    returning a short list that would tier too low. Renames return both the new
    and the previous name, so renaming a sensitive file does not escape the tier.
    Memoised for ``_CHANGED_PATHS_TTL_SECONDS`` per (repo, number).
    """
    key = (slug, pr_number)
    cached = _changed_paths_cache.get(key)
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

_REVIEW_THREADS_QUERY = """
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
    merged = _review_threads_page(owner, name, pr_number, None)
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
        page = _review_threads_page(owner, name, pr_number, after)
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
        f"query={_REVIEW_THREADS_QUERY}",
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

# Each list is read in one page; a pull request with more of either is no
# carry (an unread head may hold a newer red review).
PREVIOUS_HEADS_PAGE = 50
_PREVIOUS_HEADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      timelineItems(last: 50, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
        totalCount
        nodes { ... on HeadRefForcePushedEvent { beforeCommit { oid } } }
      }
      commits(last: 50) { totalCount nodes { commit { oid } } }
    }
  }
}
"""


def previous_heads(slug: str, number: int, head: str) -> list[str]:
    """``number``'s earlier heads, newest first: what each force-push replaced,
    alternating with the pull request's own commits (a merge of the base keeps
    the earlier head as a parent)."""
    owner, name = slug.split("/", 1)
    data = gh_json(
        [
            "graphql",
            "-f",
            f"query={_PREVIOUS_HEADS_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
    )
    heads = previous_heads_from(data, head)
    if heads is None:
        raise GitHubError(f"{slug}#{number}: no pull request in the GraphQL reply")
    return heads


PREVIOUS_HEADS_QUERY = _PREVIOUS_HEADS_QUERY


def previous_heads_from(data: object, head: str) -> list[str] | None:
    """The earlier heads in a ``PREVIOUS_HEADS_QUERY`` reply, newest first, or
    None when the reply names no pull request. Raises ``GitHubError`` when
    either list is longer than one page: an incomplete list proves nothing."""
    pull = (
        (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
        if isinstance(data, dict)
        else None
    )
    if not isinstance(pull, dict):
        return None
    for key in ("timelineItems", "commits"):
        total = (pull.get(key) or {}).get("totalCount")
        if not isinstance(total, int) or total > PREVIOUS_HEADS_PAGE:
            raise GitHubError(f"earlier heads: {key} incomplete ({total!r})")
    forced = [
        ((n or {}).get("beforeCommit") or {}).get("oid")
        for n in ((pull.get("timelineItems") or {}).get("nodes") or [])
    ]
    commits = [
        ((n or {}).get("commit") or {}).get("oid")
        for n in ((pull.get("commits") or {}).get("nodes") or [])
    ]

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
