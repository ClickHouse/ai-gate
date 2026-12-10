from __future__ import annotations

import json
import subprocess

import pytest

from aigate import github, threads


def _realistic_error(args_str, stderr):
    # Mirrors gh_json's exact message shape: "gh api <args> failed: <stderr>".
    return github.GitHubError(f"gh api {args_str} failed: {stderr}")


def test_is_missing_matches_a_real_404_in_stderr():
    exc = _realistic_error("repos/o/r/pulls/1", "HTTP 404: Not Found")
    assert github._is_missing(exc)


def test_is_missing_does_not_misfire_on_a_404_only_in_the_request_path():
    # The number is in the args, not stderr; a rate limit is not "missing".
    exc = _realistic_error("repos/o/r/pulls/404", "HTTP 403: rate limit exceeded")
    assert not github._is_missing(exc)


def test_is_missing_does_not_misfire_on_a_sha_containing_404():
    exc = _realistic_error(
        "repos/o/r/commits/a40400000000.../pulls",
        "HTTP 403: API rate limit exceeded",
    )
    assert not github._is_missing(exc)


def test_is_missing_rejects_422_as_a_marker():
    # 422 is a generic validation failure, not evidence the commit is missing.
    exc = _realistic_error("repos/o/r/compare/a...b", "HTTP 422: Validation Failed")
    assert not github._is_missing(exc)


def test_is_missing_falls_back_to_whole_string_if_unrecognised_shape():
    exc = RuntimeError("something else entirely: 404 Not Found")
    assert github._is_missing(exc)


def test_pull_detail_returns_none_on_missing_pr(mocker):
    mocker.patch.object(
        github,
        "gh_json",
        side_effect=_realistic_error("repos/o/r/pulls/999", "HTTP 404: Not Found"),
    )
    assert github.pull_detail("o/r", 999) is None


def test_pull_detail_propagates_a_real_failure(mocker):
    mocker.patch.object(
        github,
        "gh_json",
        side_effect=_realistic_error("repos/o/r/pulls/999", "HTTP 500: internal error"),
    )
    try:
        github.pull_detail("o/r", 999)
        raised = False
    except github.GitHubError:
        raised = True
    assert raised


def _proc(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def test_read_config_text_fails_closed_on_a_directory(mocker):
    # A directory lists entries instead of returning a file's content.
    mocker.patch.object(github.subprocess, "run", return_value=_proc('[{"name": "x"}]'))
    with pytest.raises(github.GitHubError):
        github.read_config_text("o/r", "main", ".github/ai-gate.yml")


def test_read_config_text_fails_closed_on_garbage(mocker):
    mocker.patch.object(github.subprocess, "run", return_value=_proc("<html>"))
    with pytest.raises(github.GitHubError):
        github.read_config_text("o/r", "main", ".github/ai-gate.yml")


def test_a_hung_gh_call_becomes_a_github_error(mocker):
    mocker.patch.object(
        github.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(["gh"], github.GH_TIMEOUT_SECONDS),
    )
    with pytest.raises(github.GitHubError, match="timed out"):
        github.gh_json(["repos/o/r"])


def test_a_dropped_read_is_retried_and_then_succeeds(mocker):
    # gh itself fails with this when GitHub returns an empty or cut-off body.
    sleep = mocker.patch.object(github.time, "sleep")
    run = mocker.patch.object(
        github.subprocess,
        "run",
        side_effect=[
            _proc(returncode=1, stderr="unexpected end of JSON input"),
            _proc(returncode=1, stderr="HTTP 502: Bad Gateway"),
            _proc('[{"number": 7}]'),
        ],
    )
    assert github.gh_json(["repos/o/r/commits/abc/pulls"]) == [{"number": 7}]
    assert run.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [1, 3]


def test_a_read_that_keeps_dropping_becomes_a_github_error(mocker):
    mocker.patch.object(github.time, "sleep")
    run = mocker.patch.object(
        github.subprocess,
        "run",
        return_value=_proc(returncode=1, stderr="unexpected end of JSON input"),
    )
    with pytest.raises(github.GitHubError, match="unexpected end of JSON input"):
        github.gh_json(["repos/o/r/commits/abc/pulls"])
    assert run.call_count == github.GH_READ_ATTEMPTS


@pytest.mark.parametrize(
    "stderr",
    [
        "HTTP 404: Not Found",
        "HTTP 403: API rate limit exceeded",
        "HTTP 401: Bad credentials",
    ],
)
def test_a_refusal_is_not_retried(mocker, stderr):
    sleep = mocker.patch.object(github.time, "sleep")
    run = mocker.patch.object(
        github.subprocess, "run", return_value=_proc(returncode=1, stderr=stderr)
    )
    with pytest.raises(github.GitHubError, match=stderr):
        github.gh_json(["repos/o/r/pulls/1"])
    assert run.call_count == 1
    sleep.assert_not_called()


def test_changed_paths_is_read_once_per_pull_request(mocker):
    # The policy and the approver's floor both need it in one run.
    gh = mocker.patch.object(github, "gh_json", return_value=[[{"filename": "a.py"}]])
    assert github.changed_paths("o/r", 7) == ["a.py"]
    assert github.changed_paths("o/r", 7) == ["a.py"]
    assert gh.call_count == 1
    github.changed_paths("o/r", 8)
    assert gh.call_count == 2


def test_a_fresh_read_skips_the_cache_and_refreshes_it(mocker):
    # The list can change without the head moving (the base gained one of
    # the branch's commits): the approver's last check reads it fresh.
    gh = mocker.patch.object(
        github,
        "gh_json",
        side_effect=[[[{"filename": "a.py"}]], [[{"filename": "b.py"}]]],
    )
    assert github.changed_paths("o/r", 7) == ["a.py"]
    assert github.changed_paths("o/r", 7, fresh=True) == ["b.py"]
    assert github.changed_paths("o/r", 7) == ["b.py"]  # the fresh one is kept
    assert gh.call_count == 2


def test_changed_paths_cache_never_hides_a_refusal_or_failure(mocker):
    gh = mocker.patch.object(
        github, "gh_json", side_effect=_realistic_error("x", "HTTP 502")
    )
    for _ in range(2):
        with pytest.raises(github.GitHubError):
            github.changed_paths("o/r", 7)
    assert gh.call_count == 2


def test_team_members_404_is_a_refusal_not_a_transient_failure(mocker):
    # macos-signing #9: GitHub answers 404 when the token cannot see the team.
    # That does not change on a retry, same as a 403.
    mocker.patch.object(
        github,
        "_gh_list",
        side_effect=_realistic_error(
            "orgs/ClickHouse/teams/product-security/members --paginate --slurp",
            "gh: Not Found (HTTP 404)",
        ),
    )
    with pytest.raises(github.GitHubRefusalError, match="product-security") as info:
        github.team_members("ClickHouse", "product-security")
    assert "cannot see" in str(info.value)


def test_team_members_403_is_a_refusal_not_a_transient_failure(mocker):
    mocker.patch.object(
        github,
        "_gh_list",
        side_effect=_realistic_error(
            "orgs/o/teams/t/members", "HTTP 403: Resource not accessible by integration"
        ),
    )
    with pytest.raises(github.GitHubRefusalError, match="read:org"):
        github.team_members("o", "t")


def test_team_members_other_failures_stay_transient(mocker):
    mocker.patch.object(
        github,
        "_gh_list",
        side_effect=_realistic_error("orgs/o/teams/t/members", "HTTP 502: Bad Gateway"),
    )
    with pytest.raises(github.GitHubError) as info:
        github.team_members("o", "t")
    assert not isinstance(info.value, github.GitHubRefusalError)


@pytest.mark.parametrize(
    "stderr",
    [
        "gh: API rate limit exceeded for installation ID 123. (HTTP 403)",
        "gh: You have exceeded a secondary rate limit. Please wait a few minutes "
        "before you try again. (HTTP 403)",
        "HTTP 403: API Rate Limit Exceeded",
        "gh: You have triggered an abuse detection mechanism and have been "
        "temporarily blocked from content creation. (HTTP 403)",
        "gh: Secondary rate: too many requests (HTTP 403)",
    ],
)
def test_a_rate_limited_403_is_transient_not_a_refusal(mocker, stderr):
    # A retry is exactly what clears a rate limit; calling it a refusal would
    # make the gate (and the approver) treat a busy hour as a verdict.
    exc = _realistic_error("orgs/o/teams/t/members --paginate", stderr)
    assert not github._is_forbidden(exc)
    mocker.patch.object(github, "_gh_list", side_effect=exc)
    with pytest.raises(github.GitHubError) as info:
        github.team_members("o", "t")
    assert not isinstance(info.value, github.GitHubRefusalError)


def test_a_permission_403_is_still_a_refusal():
    for stderr in (
        "HTTP 403: Resource not accessible by integration",
        "gh: Must have admin rights to Repository. (HTTP 403)",
        "HTTP 403: Forbidden",
    ):
        assert github._is_forbidden(_realistic_error("orgs/o/teams/t/members", stderr))


@pytest.mark.parametrize(
    "path,sent",
    [
        (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
        (".github/workflows/ci.yml#.yml", ".github/workflows/ci.yml%23.yml"),
        (".github/workflows/ci.yml?x=.yml", ".github/workflows/ci.yml%3Fx%3D.yml"),
        (".github/workflows/%63i.yml", ".github/workflows/%2563i.yml"),
    ],
)
def test_read_config_text_encodes_the_path(mocker, path, sent):
    # A `#`, `?` or `%` in a file name must not turn the read into another
    # file, or drop the `ref`.
    run = mocker.patch.object(
        github, "_run", return_value=_proc(stdout='{"content": "eA=="}')
    )
    assert github.read_config_text("o/r", "abc", path) == "x"
    assert run.call_args.args[0][2] == f"repos/o/r/contents/{sent}"


# Native stacked pull requests: GitHub evaluates every pull request of a
# stack against the rules of the stack's base and merges the stack into it,
# so that, not the branch of the pull request below, is where it lands.
STACKED = {
    "number": 3,
    "head": {"sha": "c" * 40},
    "base": {"ref": "feature-2"},
    "stack": {"base": {"ref": "main", "sha": "a" * 40}, "position": 3, "size": 3},
}


@pytest.mark.parametrize(
    "pull,lands",
    [
        (STACKED, "main"),
        ({"base": {"ref": "main"}}, "main"),
        ({"base": {"ref": "main"}, "stack": None}, "main"),
        ({"base": {"ref": "release-1"}, "stack": {"base": {}}}, "release-1"),
        ({}, None),
    ],
)
def test_landing_branch_is_the_stack_base_else_the_base(pull, lands):
    assert github.landing_branch(pull) == lands


def test_resolve_pull_lands_a_stacked_pull_request_on_its_stack_base():
    pull = github.resolve_pull({"pull_request": STACKED}, "o/r")
    assert pull.base_ref == "main"


def test_shared_head_pull_requests_land_on_their_stack_base(mocker):
    mocker.patch.object(github, "gh_json", return_value=[{**STACKED, "state": "open"}])
    (ref,) = github.open_pull_refs_for_sha("o/r", "c" * 40)
    assert ref.base_ref == "main"


def _threads_page(ids, *, more, cursor=None):
    nodes = [{"id": i, "isResolved": False, "comments": {"nodes": []}} for i in ids]
    return _proc(
        stdout=json.dumps(
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "author": {"login": "a"},
                            "reviewThreads": {
                                "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                                "nodes": nodes,
                            },
                        }
                    }
                }
            }
        )
    )


def _merged_ids(payload):
    return [
        n["id"]
        for n in payload["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    ]


def test_review_threads_follows_the_pages_and_merges_them(mocker):
    run = mocker.patch.object(
        github,
        "_run",
        side_effect=[
            _threads_page(["t1", "t2"], more=True, cursor="c1"),
            _threads_page(["t3"], more=False),
        ],
    )
    payload = github.review_threads("o/r", 5)
    assert _merged_ids(payload) == ["t1", "t2", "t3"]
    # The second request carries the first page's cursor, the first has none.
    assert "after=c1" in run.call_args_list[1].args[0]
    assert not any(a.startswith("after=") for a in run.call_args_list[0].args[0])
    # A complete list reads as not truncated.
    assert threads.has_more_threads(payload) is False


def test_review_threads_past_the_page_cap_still_reads_as_truncated(mocker):
    pages = iter(
        _threads_page([f"t{i}"], more=True, cursor=f"c{i}") for i in range(1000)
    )
    mocker.patch.object(github, "_run", side_effect=lambda *a, **k: next(pages))
    payload = github.review_threads("o/r", 5)
    assert len(_merged_ids(payload)) == github._MAX_THREAD_PAGES
    assert threads.has_more_threads(payload) is True


def test_review_threads_without_a_pull_request_is_refused(mocker):
    # The parser reads a reply with no pull request as "no findings".
    mocker.patch.object(
        github, "_run", return_value=_proc(stdout='{"errors": [{"message": "x"}]}')
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


def test_review_threads_reads_a_single_page_with_one_request(mocker):
    run = mocker.patch.object(
        github, "_run", return_value=_threads_page(["t1"], more=False)
    )
    github.review_threads("o/r", 5)
    assert run.call_count == 1


def test_review_threads_a_later_page_without_the_pull_request_is_refused(mocker):
    # A read that goes wrong half way is a failed read a rerun can fix, not a
    # list "over the cap" (which says a rerun cannot help).
    mocker.patch.object(
        github,
        "_run",
        side_effect=[
            _threads_page(["t1"], more=True, cursor="c1"),
            _proc(stdout='{"errors": [{"message": "x"}]}'),
        ],
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


def test_review_threads_with_more_pages_but_no_cursor_is_refused(mocker):
    mocker.patch.object(
        github, "_run", return_value=_threads_page(["t1"], more=True, cursor=None)
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


def _reply(threads, errors=None):
    body = {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
    if errors:
        body["errors"] = errors
    return _proc(stdout=json.dumps(body))


_LATER_PARTIAL = [
    _reply(None, errors=[{"message": "x"}]),
    _reply(None),
    _reply({"nodes": []}),
    _reply({"nodes": [], "pageInfo": {}}),
    _reply({"nodes": [], "pageInfo": {"hasNextPage": False}}, errors=[{"m": "x"}]),
    _reply({"nodes": [None], "pageInfo": {"hasNextPage": False}}),
]


@pytest.mark.parametrize("later", range(len(_LATER_PARTIAL)))
def test_review_threads_a_partial_later_page_is_refused(mocker, later):
    mocker.patch.object(
        github,
        "_run",
        side_effect=[
            _threads_page(["t1"], more=True, cursor="c1"),
            _LATER_PARTIAL[later],
        ],
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


@pytest.mark.parametrize("first", range(len(_LATER_PARTIAL)))
def test_review_threads_a_partial_first_page_is_refused(mocker, first):
    # GraphQL `errors` next to a usable pull request can leave null thread
    # nodes, which the parser skips: an open finding would vanish.
    mocker.patch.object(github, "_run", return_value=_LATER_PARTIAL[first])
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


def test_review_threads_a_first_page_with_errors_and_threads_is_refused(mocker):
    mocker.patch.object(
        github,
        "_run",
        return_value=_reply(
            {
                "nodes": [{"id": "t1", "isResolved": False, "comments": {"nodes": []}}],
                "pageInfo": {"hasNextPage": False},
            },
            errors=[{"message": "partial"}],
        ),
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


def test_review_threads_a_thread_seen_on_two_pages_is_kept_once(mocker):
    mocker.patch.object(
        github,
        "_run",
        side_effect=[
            _threads_page(["t1", "t2"], more=True, cursor="c1"),
            _threads_page(["t2", "t3"], more=False),
        ],
    )
    assert _merged_ids(github.review_threads("o/r", 5)) == ["t1", "t2", "t3"]


@pytest.mark.parametrize("threads_value", ["null", "[]", '"x"'])
def test_review_threads_a_first_page_without_a_thread_list_is_refused(
    mocker, threads_value
):
    # A pull request with a null or malformed reviewThreads is a partial reply,
    # not an empty review: GitHubError, which every caller fails closed on.
    mocker.patch.object(
        github,
        "_run",
        return_value=_proc(
            stdout=json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {"reviewThreads": json.loads(threads_value)}
                        }
                    }
                }
            )
        ),
    )
    with pytest.raises(github.GitHubError):
        github.review_threads("o/r", 5)


# --- a custom role counts as the built-in role it grants ---------------------

_PERMISSION_FIXTURE = (
    __import__("pathlib").Path(__file__).parent
    / "fixtures"
    / "collaborator_permission_custom_maintain_live.json"
)


def test_a_custom_role_based_on_maintain_is_maintain(mocker):
    # LIVE 2026-12-03: role_name is the custom role's name and the legacy
    # permission folds it to write; user.permissions carries what it grants.
    payload = json.loads(_PERMISSION_FIXTURE.read_text())
    assert (payload["role_name"], payload["permission"]) == (
        "custom-maintain",
        "write",
    )
    mocker.patch.object(github, "gh_json", return_value=payload)
    assert github.repo_role_name("o/r", "maintainer") == "maintain"


@pytest.mark.parametrize(
    "payload,role",
    [
        ({"role_name": "maintain"}, "maintain"),
        ({"role_name": "Admin"}, "admin"),
        # A built-in role_name is taken as is, whatever the flags say.
        ({"role_name": "write", "user": {"permissions": {"maintain": True}}}, "write"),
        (
            {"role_name": "custom", "user": {"permissions": {"push": True}}},
            "write",
        ),
        ({"role_name": "custom", "user": {"permissions": {"triage": True}}}, "triage"),
        # A custom name with no readable flags is no role: never maintain.
        ({"role_name": "custom"}, None),
        ({"role_name": "custom", "user": {"permissions": "maintain"}}, None),
        ({"role_name": "maintain-everything", "user": {"permissions": {}}}, None),
        # Malformed: no role, never an exception.
        ({"role_name": "custom", "user": "maintain"}, None),
        ({"role_name": "custom", "user": ["maintain"]}, None),
        ({"role_name": "custom", "user": {"permissions": {"maintain": "true"}}}, None),
        (None, None),
    ],
)
def test_effective_role(payload, role):
    assert github.effective_role(payload) == role
