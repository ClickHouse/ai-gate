"""A maintainer's reply-and-resolve accepts a finding; a re-run does not.

Thread payloads follow the GraphQL ``reviewThreads`` shape the gate queries
(``Bot.login`` comes back without ``[bot]``: Bugbot is ``cursor``). Roles follow
REST ``collaborators/{login}/permission``, where a maintainer reads
``"permission": "write", "role_name": "maintain"``.
"""

from __future__ import annotations

import pytest
from test_cli import _gate_comment, _patch_event

from aigate import cli, github, threads
from aigate.gate import FAILURE, SUCCESS, Signal, decide
from aigate.ledger import Disposition, FindingFacts, dispose
from aigate.reviewers import REVIEWERS

BUGBOT = REVIEWERS["bugbot"].app_slug

PERMISSION = {
    # repos/{slug}/collaborators/{login}/permission, trimmed.
    "maintainer": {"permission": "write", "role_name": "maintain"},
    "owner": {"permission": "admin", "role_name": "admin"},
    "dev": {"permission": "write", "role_name": "write"},
}


# Cursor Bugbot's check summaries (output.summary), trimmed from a live run.
FOUND_ONE = (
    "Bugbot Analysis Progress (8m 5s elapsed)\n\n"
    "**Final Result:** Bugbot completed review and found 1 potential issue.\n"
)
FOUND_NONE = "**Final Result:** Bugbot completed review - no issues found! ✅\n"


def _run(conclusion, at, summary=None):
    if summary is None:
        summary = FOUND_ONE if conclusion == "neutral" else FOUND_NONE
    return Signal(
        app_slug=BUGBOT,
        name="Cursor Bugbot",
        conclusion=conclusion,
        started_at=at,
        completed_at=at,
        summary=summary,
    )


def _thread(
    *,
    resolved_by=None,
    replies=(),
    outdated=False,
    path=".github/workflows/x.yml",
    more_comments=False,
    commit="abc",
):
    comments = [
        {
            "url": "https://x/1",
            "author": {"login": "cursor"},
            "originalCommit": {"oid": commit},
        }
    ]
    comments += [{"url": "https://x/r", "author": {"login": who}} for who in replies]
    return {
        "id": "PRRT_1",
        "isResolved": resolved_by is not None,
        "isOutdated": outdated,
        "path": path,
        "resolvedBy": {"login": resolved_by} if resolved_by else None,
        "comments": {"pageInfo": {"hasNextPage": more_comments}, "nodes": comments},
    }


def _payload(*nodes, author="maintainer"):
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {"login": author},
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": list(nodes),
                    },
                }
            }
        }
    }


def _setup(mocker, signals, *nodes, author="maintainer", role_error=False):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=signals)
    mocker.patch.object(
        github, "review_threads", return_value=_payload(*nodes, author=author)
    )

    def role(slug, login):
        if role_error:
            raise github.GitHubError("HTTP 502")
        return PERMISSION.get(login, {}).get("role_name")

    mocker.patch.object(github, "repo_role_name", side_effect=role)
    return post


NEUTRAL = [_run("neutral", "2026-11-27T01:13:00Z")]
NEUTRAL_THEN_CLEAN = [
    _run("neutral", "2026-11-27T01:13:00Z"),
    _run(SUCCESS, "2026-11-27T05:46:00Z"),
]


# --- findings reported by the latest run --------------------------------------


@pytest.mark.parametrize("login", ["maintainer", "owner"])
def test_a_maintainer_reply_and_resolve_greens_reported_findings(mocker, login):
    post = _setup(mocker, NEUTRAL, _thread(resolved_by=login, replies=[login]))
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"
    assert post.call_args.args[5] == "AI review findings accepted by a maintainer"


def test_a_maintainer_resolve_without_a_reply_stays_red(mocker):
    _setup(mocker, NEUTRAL, _thread(resolved_by="maintainer"))
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Resolved without a reply (1)" in body
    assert "resolved by @maintainer" in body
    assert "@maintainer: reply in each thread and resolve it again" in body


def test_an_author_with_write_only_stays_red_with_a_reply(mocker):
    _setup(mocker, NEUTRAL, _thread(resolved_by="dev", replies=["dev"]), author="dev")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "AI review findings not accepted" in body
    assert "a maintainer of the repository" in body


def test_a_reply_from_someone_else_does_not_count_for_the_resolver(mocker):
    _setup(mocker, NEUTRAL, _thread(resolved_by="maintainer", replies=["dev"]))
    assert cli.main(["gate"]) == 1


def test_an_unreadable_role_stays_red(mocker):
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
        role_error=True,
    )
    assert cli.main(["gate"]) == 1


def test_a_truncated_comment_list_does_not_count_a_reply(mocker):
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", replies=["maintainer"], more_comments=True),
    )
    assert cli.main(["gate"]) == 1


def test_an_open_finding_beside_an_accepted_one_stays_red(mocker):
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
        _thread(path="src/a.py"),
    )
    assert cli.main(["gate"]) == 1
    assert "Unresolved findings (1):" in _gate_comment()


def test_open_findings_only_keep_the_reviewer_message_and_name_the_way_out(mocker):
    _setup(mocker, NEUTRAL, _thread())
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Cursor Bugbot found issues" in body
    assert cli._accept_step() in body


def test_accepted_findings_still_need_the_commit_to_be_this_pull_requests(mocker):
    _setup(mocker, NEUTRAL, _thread(resolved_by="maintainer", replies=["maintainer"]))
    mocker.patch.object(github, "other_pulls_containing", return_value=[7])
    mocker.patch.object(github, "shared_commit_reasons", return_value={})
    assert cli.main(["gate"]) == 1


def test_a_human_approval_still_stands_in(mocker):
    from test_cli import _approval

    post = _setup(
        mocker, NEUTRAL, _thread(resolved_by="dev", replies=["dev"]), author="dev"
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@reviewer" in body
    assert "1 AI review finding was left open" in body
    assert "overrides the AI review" in body
    assert post.call_args.args[4] == "success"
    assert post.call_args.args[5] == "Human approval in place of AI review"
    assert "1 AI review finding was left open" in post.call_args.args[6]


def test_a_human_approval_overrides_findings_a_later_clean_run_did_not_clear(mocker):
    # The live shape: Bugbot's latest run is clean, an earlier run's finding
    # was resolved by the author (not a maintainer) and by the reviewer bot.
    from test_cli import _approval

    _setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _thread(resolved_by="dev", replies=["dev"]),
        _thread(resolved_by="cursor", path="src/a.go"),
        author="dev",
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("Flipmonster")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@Flipmonster" in body
    assert "2 AI review findings were left open" in body
    assert "overrides the AI review" in body


# --- a later clean run on the same commit (re-run without a push) -------------


def test_a_clean_rerun_does_not_clear_an_authors_own_dismissal(mocker):
    # Findings, the author resolved them, `bugbot run`, clean on the same
    # commit.
    post = _setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _thread(resolved_by="dev", replies=["dev"]),
        author="dev",
    )
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] == "failure"
    assert "A later clean run on the same commit does not clear them" in (
        _gate_comment()
    )


def test_a_clean_rerun_does_not_clear_a_finding_bugbot_resolved_itself(mocker):
    _setup(mocker, NEUTRAL_THEN_CLEAN, _thread(resolved_by="cursor"))
    assert cli.main(["gate"]) == 1


def test_a_finding_the_reviewer_resolved_on_an_earlier_commit_is_withdrawn(mocker):
    # The reviewer resolved its own finding of an earlier commit once a later
    # push fixed it: a new push starts fresh, so only this commit's finding,
    # which a maintainer accepted, is judged.
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="cursor[bot]", commit="0ld"),
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 0


def test_the_reviewer_resolving_its_finding_on_this_commit_is_not_withdrawn(mocker):
    # The same code re-reviewed clean does not clear what an earlier run found.
    _setup(mocker, NEUTRAL_THEN_CLEAN, _thread(resolved_by="cursor[bot]"))
    assert cli.main(["gate"]) == 1


def test_a_person_with_the_reviewers_name_does_not_withdraw_a_finding(mocker):
    # Only the App's own resolve carries ``[bot]``; a user login cannot.
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="cursor", commit="0ld"),
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 1
    assert "found on `0ld`" in _gate_comment()


def test_not_accepted_findings_are_grouped_by_what_fixes_them(mocker):
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", path="a.py"),
        _thread(resolved_by="dev", replies=["dev"], path="b.py"),
        author="dev",
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Resolved without a reply (1)" in body
    assert "@maintainer: reply in each thread and resolve it again" in body
    assert "without the maintain or admin role (1).** @dev has write access" in body
    no_reply, no_role = body.index("a.py"), body.index("b.py")
    assert body.index("Resolved without a reply") < no_reply < no_role


def test_a_clean_rerun_does_not_clear_an_open_finding(mocker):
    _setup(mocker, NEUTRAL_THEN_CLEAN, _thread())
    assert cli.main(["gate"]) == 1


def test_a_clean_rerun_after_a_maintainer_accepted_is_green(mocker):
    _setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 0


def test_a_new_push_starts_fresh(mocker):
    # The head's only run is clean: earlier commits' findings do not stick.
    post = _setup(
        mocker,
        [_run(SUCCESS, "2026-11-27T05:46:00Z")],
        _thread(resolved_by="dev", replies=["dev"]),
        author="dev",
    )
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[5] == "AI review passed"


def test_an_outdated_resolved_thread_is_not_judged_on_a_new_head(mocker):
    _setup(
        mocker,
        [_run(SUCCESS, "2026-11-27T05:46:00Z")],
        _thread(resolved_by="dev", outdated=True),
    )
    assert cli.main(["gate"]) == 0


def test_only_outdated_threads_after_findings_on_this_commit_stay_red(mocker):
    # On one commit a thread goes outdated only when the base changed: nothing
    # on the current code shows the findings were accepted.
    _setup(mocker, NEUTRAL_THEN_CLEAN, _thread(resolved_by="dev", outdated=True))
    assert cli.main(["gate"]) == 1


# --- the pure parts ---------------------------------------------------------


def test_decide_flags_findings_from_an_earlier_run_on_the_head():
    d = decide(["bugbot"], NEUTRAL_THEN_CLEAN)
    assert d.outcome == SUCCESS and d.findings_on_head and not d.findings_only
    d = decide(["bugbot"], NEUTRAL)
    assert d.findings_on_head and d.findings_only
    d = decide(["bugbot"], [_run("cancelled", "2026-11-27T01:13:00Z")])
    assert not d.findings_on_head and not d.findings_only


def test_threads_record_repliers_without_the_bot_suffix():
    _, [f] = threads.parse_review_threads(
        _payload(_thread(resolved_by="Maintainer", replies=["MAINTAINER", "x[bot]"])),
        "cursor[bot]",
    )
    assert f.replied_by("maintainer") and f.replied_by("x")
    _, [g] = threads.parse_review_threads(
        _payload(_thread(replies=["maintainer"], more_comments=True)), "cursor[bot]"
    )
    assert not g.replied_by("maintainer")


def test_the_ledger_accepts_a_maintainers_reply_and_resolve():
    facts = {
        "finding_id": "t",
        "resolved": True,
        "has_machine_evidence": False,
        "resolver_is_eligible_owner": False,
        "resolver_is_author": True,
    }
    assert dispose(FindingFacts(**facts)).disposition is Disposition.HAND_WAVED
    accepted = dispose(FindingFacts(**facts, resolver_is_maintainer_with_reply=True))
    assert accepted.disposition is Disposition.OWNER_ACCEPTED
    assert accepted.is_green


# --- under a repository policy ----------------------------------------------


def _policy_setup(mocker, signals, node, *, policy, roles):
    import test_enforce as te

    post = te._setup(mocker, policy=policy, paths=["src/a.py"], threads=[node])
    mocker.patch.object(github, "signals_for", return_value=signals)
    mocker.patch.object(
        github,
        "repo_role_name",
        side_effect=lambda slug, login: roles.get(login),
    )
    return post


def _policy_thread(resolved_by, replies):
    import test_enforce as te

    node = _thread(
        resolved_by=resolved_by, replies=replies, path="src/a.py", commit=te.HEAD
    )
    node["comments"]["nodes"][0]["author"] = {"login": "cursor"}
    return node


def test_under_a_policy_a_maintainer_author_accepts_their_own_finding(mocker):
    import test_enforce as te

    post = _policy_setup(
        mocker,
        NEUTRAL,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "maintain"},
    )
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_under_a_policy_a_write_author_still_needs_an_owner(mocker):
    import test_enforce as te

    _policy_setup(
        mocker,
        NEUTRAL,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "write"},
    )
    assert cli.main(["gate"]) == 1


def test_under_a_policy_dismissal_reviewers_are_still_required(mocker):
    # security_dismissal_reviewers is stricter than a maintainer's acceptance.
    import test_enforce as te

    _policy_setup(
        mocker,
        NEUTRAL,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY,
        roles={te.AUTHOR: "maintain"},
    )
    assert cli.main(["gate"]) == 1


def test_under_a_policy_a_clean_rerun_keeps_an_authors_dismissal_red(mocker):
    import test_enforce as te

    _policy_setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "write"},
    )
    assert cli.main(["gate"]) == 1


# --- ways around the sticky rule ---------------------------------------------


def test_a_superseded_run_github_hides_by_default_still_sticks(mocker):
    # GitHub lists only each check's latest run unless asked for filter=all.
    _setup(mocker, [], _thread(resolved_by="dev", replies=["dev"]), author="dev")
    latest = [_run(SUCCESS, "2026-11-27T05:46:00Z")]
    mocker.patch.object(
        github,
        "signals_for",
        side_effect=lambda slug, sha, all_runs=False: (
            NEUTRAL_THEN_CLEAN if all_runs else latest
        ),
    )
    assert cli.main(["gate"]) == 1
    assert "does not clear them" in _gate_comment()


def test_retargeting_does_not_reset_the_sticky_rule(mocker):
    # Findings, retarget away and back, a clean re-run after the base change.
    _setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _thread(resolved_by="dev", replies=["dev"]),
        author="dev",
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T02:00:00Z")
    assert cli.main(["gate"]) == 1


def test_deleted_findings_do_not_pass_a_clean_rerun(mocker):
    _setup(mocker, NEUTRAL_THEN_CLEAN, author="dev")
    assert cli.main(["gate"]) == 1
    assert "AI review findings cannot be found" in _gate_comment()


def test_the_full_history_is_asked_for(mocker):
    gh = mocker.patch.object(github, "gh_json", return_value=[{"check_runs": []}])
    github.signals_for("o/r", "a" * 40, all_runs=True)
    assert gh.call_args.args[0][0].endswith("/check-runs?filter=all")
    github.signals_for("o/r", "a" * 40)
    assert gh.call_args.args[0][0].endswith("/check-runs")


def test_under_a_policy_findings_with_no_thread_left_stay_red(mocker):
    import test_enforce as te

    post = te._setup(mocker, policy=te.POLICY_NO_SECURITY, paths=["src/a.py"])
    mocker.patch.object(github, "signals_for", return_value=NEUTRAL)
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] == "failure"


def test_under_a_policy_deleted_findings_do_not_pass_a_clean_rerun(mocker):
    import test_enforce as te

    te._setup(mocker, policy=te.POLICY_NO_SECURITY, paths=["src/a.py"])
    mocker.patch.object(github, "signals_for", return_value=NEUTRAL_THEN_CLEAN)
    assert cli.main(["gate"]) == 1


def test_a_deleted_finding_is_missed_even_beside_an_accepted_one(mocker):
    # Bugbot found two; a maintainer accepted one; the other was deleted.
    two = [
        _run(
            "neutral",
            "2026-11-27T01:13:00Z",
            FOUND_ONE.replace("1 potential issue", "2 potential issues"),
        )
    ]
    _setup(mocker, two, _thread(resolved_by="maintainer", replies=["maintainer"]))
    assert cli.main(["gate"]) == 1
    assert "reported 2 finding(s) on this commit but only 1" in _gate_comment()


def test_a_deleted_finding_is_missed_after_a_clean_rerun(mocker):
    runs = [
        _run(
            "neutral",
            "2026-11-27T01:13:00Z",
            FOUND_ONE.replace("1 potential issue", "2 potential issues"),
        ),
        _run(SUCCESS, "2026-11-27T05:46:00Z"),
    ]
    _setup(mocker, runs, _thread(resolved_by="maintainer", replies=["maintainer"]))
    assert cli.main(["gate"]) == 1


def test_a_thread_from_another_commit_does_not_count_for_this_one(mocker):
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", replies=["maintainer"], commit="0ld"),
    )
    assert cli.main(["gate"]) == 1


# LIVE 2026-12-18: langfuse/infrastructure#1906. Neutral, and no thread posted.
UNPOSTED_ONE = (
    "Bugbot Analysis Progress (2m 27s elapsed)\n\n"
    "✅ Gathered PR context (4s)\n✅ Completed bug detection (2m 20s)\n"
    "✅ Posted analysis results (3s)\n\n"
    "**Final Result:** Bugbot completed review but failed to post 1 issue.\n\n"
    "Request ID: redacted\n"
)


def test_an_unposted_wording_is_a_count_not_an_unknown_summary():
    summary = "**Final Result:** Bugbot completed review but failed to post 2 issues."
    got = cli._reported_findings(["bugbot"], [_run("neutral", "t", summary)])
    assert (got.count, got.unposted, got.unknown) == (2, 2, False)


def test_a_clean_rerun_does_not_clear_findings_bugbot_failed_to_post(mocker, capsys):
    # Run 1 concluded neutral and posted no thread. Run 2 on the same commit
    # was a clean review. The finding was stated, nobody accepted it, and the
    # code did not change, so the clean run does not clear it. The sentence is
    # known, so this is not "history cannot be trusted".
    cli._REPORTED_WORDINGS.clear()
    runs = [
        _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run(SUCCESS, "2026-12-18T16:28:29Z"),
    ]
    _setup(mocker, runs, author="dev")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "AI review findings cannot be found" in body
    assert "failed to post it" in body
    assert "does not clear it" in body
    assert "history cannot be trusted" not in body
    assert "bugbot-unknown-wording" not in capsys.readouterr().err


def test_an_unposted_run_on_its_own_names_the_missing_thread(mocker):
    _setup(mocker, [_run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE)])
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "Fix the findings and push" not in body


def test_a_missing_posted_finding_is_named_beside_an_unposted_one(mocker):
    # No thread left. The message names the unposted issue and the posted
    # findings whose threads are gone, not only the smaller unposted count.
    found_two = FOUND_ONE.replace("1 potential issue", "2 potential issues")
    runs = [
        _run("neutral", "2026-12-18T15:00:00Z", found_two),
        _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run(SUCCESS, "2026-12-18T16:28:29Z"),
    ]
    _setup(mocker, runs, author="dev")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "2 other findings" in body
    assert "deleted, or posted elsewhere" in body


def test_one_accepted_thread_does_not_cover_an_earlier_unposted_finding(mocker):
    # The unposted count and a later posted finding add up. The posted
    # finding's thread is on the head, so the shortfall is the unposted
    # issue, not a deleted thread.
    runs = [
        _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run("neutral", "2026-12-18T16:28:29Z", FOUND_ONE),
    ]
    _setup(
        mocker,
        runs,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "does not cover it" in body
    assert "does not clear them" in body
    assert "reported 2 finding(s)" not in body


def test_accepted_threads_that_cover_the_count_still_leave_an_unposted_finding(
    mocker,
):
    # on_head >= reported.count, and one of the count was never posted.
    # Accepting every thread must not green the gate.
    runs = [
        _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run("neutral", "2026-12-18T16:28:29Z", FOUND_ONE),
    ]
    accepted = _thread(resolved_by="maintainer", replies=["maintainer"])
    _setup(mocker, runs, accepted, {**accepted, "id": "PRRT_2"})
    decision = cli.evaluate("o/r", PULL, "cursor[bot]", human_fallback=False)
    assert decision.outcome == FAILURE
    assert decision.findings_outstanding is None
    assert decision.title == "AI review findings cannot be found"
    assert "failed to post it" in decision.summary
    assert cli.ACCEPTED_TITLE not in decision.title


def test_one_accepted_thread_does_not_green_a_lone_unposted_finding(mocker):
    # Partial post: the summary says one issue was not posted, and one thread
    # is on the head. on_head >= count. Accepting that thread stays red.
    _setup(
        mocker,
        [_run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE)],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "does not clear it" in body
    assert "does not cover it" in body
    assert cli.ACCEPTED_TITLE not in body


def test_under_a_policy_an_accepted_thread_does_not_cover_an_unposted_finding(
    mocker,
):
    import test_enforce as te

    post = _policy_setup(
        mocker,
        [_run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE)],
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "maintain"},
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "does not clear it" in body
    assert "AI review findings resolved" not in body
    assert post.call_args.args[4] == "failure"


def test_a_human_approval_overrides_an_unposted_finding(mocker):
    from test_cli import _approval

    _setup(
        mocker,
        [_run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE)],
        author="dev",
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "Human approval in place of AI review" in body
    assert "could not be determined" in body
    assert "overrides the AI review" in body
    assert "0 AI review findings were left open" not in body


def test_a_human_approval_overrides_an_unposted_finding_after_a_clean_rerun(mocker):
    from test_cli import _approval

    _setup(
        mocker,
        [
            _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
            _run(SUCCESS, "2026-12-18T16:28:29Z"),
        ],
        author="dev",
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "Human approval in place of AI review" in body
    assert "could not be determined" in body
    assert "0 AI review findings were left open" not in body


def test_an_unposted_finding_with_some_threads_left_names_both(mocker):
    # on_head > 0 but short of the posted count. Name the unposted issue and
    # the posted findings whose threads are gone.
    found_two = FOUND_ONE.replace("1 potential issue", "2 potential issues")
    runs = [
        _run("neutral", "2026-12-18T15:00:00Z", found_two),
        _run("neutral", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
    ]
    _setup(
        mocker,
        runs,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "2 other findings" in body
    assert "deleted, or posted elsewhere" in body
    assert "does not clear them" in body


def test_a_failure_conclusion_that_failed_to_post_sticks_through_a_clean_rerun(
    mocker,
):
    runs = [
        _run("failure", "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run(SUCCESS, "2026-12-18T16:28:29Z"),
    ]
    _setup(mocker, runs, author="dev")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "does not clear it" in body


def test_a_success_that_failed_to_post_is_not_a_clean_pass(mocker, capsys):
    cli._REPORTED_WORDINGS.clear()
    _setup(mocker, [_run(SUCCESS, "2026-12-18T16:00:33Z", UNPOSTED_ONE)])
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "failed to post it" in body
    assert "does not clear it" in body
    assert "bugbot-unknown-wording" not in capsys.readouterr().err


def test_a_later_clean_run_does_not_clear_an_unposted_success(mocker):
    runs = [
        _run(SUCCESS, "2026-12-18T16:00:33Z", UNPOSTED_ONE),
        _run(SUCCESS, "2026-12-18T16:28:29Z"),
    ]
    _setup(mocker, runs, author="dev")
    assert cli.main(["gate"]) == 1
    assert "failed to post it" in _gate_comment()


def test_an_unposted_count_under_success_is_still_counted():
    got = cli._reported_findings(["bugbot"], [_run(SUCCESS, "t", UNPOSTED_ONE)])
    assert (got.count, got.unposted, got.unknown) == (1, 1, False)


def test_an_unposted_run_does_not_count_as_reviewed_since_a_retarget():
    assert cli._reported_on(_run("neutral", "t", UNPOSTED_ONE)) is False
    assert cli._reported_on(_run("neutral", "t", FOUND_ONE)) is True


def test_a_summary_in_an_unknown_wording_fails_closed(mocker):
    # A red run whose summary the gate cannot read: neither a later clean run
    # nor a maintainer's acceptance can green it.
    runs = [
        _run("neutral", "2026-11-27T01:13:00Z", "Bugbot Review"),
        _run(SUCCESS, "2026-11-27T05:46:00Z"),
    ]
    _setup(mocker, runs, _thread(resolved_by="maintainer", replies=["maintainer"]))
    assert cli.main(["gate"]) == 1
    assert "AI review history cannot be trusted" in _gate_comment()
    _setup(
        mocker,
        [_run("neutral", "2026-11-27T01:13:00Z", "Bugbot timed out.")],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 1


# Live summaries of Cursor Bugbot check runs (output.summary, "Final Result"
# line), captured from ClickHouse repositories on 2026-11-27.
LIVE_SUMMARIES = {
    "**Final Result:** Bugbot completed review and found 1 potential issue.": 1,
    "**Final Result:** Bugbot completed review and found 2 potential issues.": 2,
    "**Final Result:** Bugbot completed review and found 1 potential issue. "
    "3 previously reported issues remain unresolved.": 1,
    "**Final Result:** Bugbot completed review - no issues found. "
    "1 previously reported issue remain unresolved.": 0,
    "**Final Result:** Bugbot completed review - no issues found. "
    "3 previously reported issues remain unresolved.": 0,
}


@pytest.mark.parametrize("summary,count", list(LIVE_SUMMARIES.items()))
def test_the_live_wordings_are_understood(summary, count):
    got = cli._reported_findings(["bugbot"], [_run("neutral", "t", summary)])
    assert (got.count, got.unknown) == (count, False)


def test_a_clean_run_is_not_read_for_wording():
    got = cli._reported_findings(["bugbot"], [_run(SUCCESS, "t", "anything")])
    assert (got.count, got.unknown, got.runs) == (0, False, 1)


def test_findings_reported_as_failure_stick_too(mocker):
    # Bugbot set to fail on unresolved findings concludes failure.
    _setup(
        mocker,
        [
            _run("failure", "2026-11-27T01:13:00Z", FOUND_ONE),
            _run(SUCCESS, "2026-11-27T05:46:00Z"),
        ],
        _thread(resolved_by="dev", replies=["dev"]),
        author="dev",
    )
    assert cli.main(["gate"]) == 1


def test_an_outdated_thread_on_this_commit_is_still_judged(mocker):
    # Retargeting makes a thread outdated on the same commit.
    two = FOUND_ONE.replace("1 potential issue", "2 potential issues")
    runs = [
        _run("neutral", "2026-11-27T01:13:00Z", two),
        _run(SUCCESS, "2026-11-27T05:46:00Z"),
    ]
    accepted = _thread(resolved_by="maintainer", replies=["maintainer"])
    dismissed = dict(
        _thread(resolved_by="dev", replies=["dev"], outdated=True), id="PRRT_2"
    )
    _setup(mocker, runs, accepted, dismissed)
    assert cli.main(["gate"]) == 1
    # A maintainer's acceptance of it counts, outdated or not: same code.
    accepted_too = dict(
        _thread(resolved_by="maintainer", replies=["maintainer"], outdated=True),
        id="PRRT_2",
    )
    _setup(mocker, runs, accepted, accepted_too)
    assert cli.main(["gate"]) == 0


def test_new_issues_of_later_runs_add_up(mocker):
    runs = [
        _run("neutral", "2026-11-27T01:13:00Z"),
        _run("neutral", "2026-11-27T02:13:00Z"),
    ]
    one = _thread(resolved_by="maintainer", replies=["maintainer"])
    _setup(mocker, runs, one)
    assert cli.main(["gate"]) == 1  # 2 reported, 1 thread
    two = dict(one, id="PRRT_2")
    _setup(mocker, runs, one, two)
    assert cli.main(["gate"]) == 0


def test_a_run_that_started_before_the_pull_request_still_sticks(mocker):
    # The same code was reviewed for another pull request first.
    _setup(
        mocker,
        [
            _run("neutral", "1999-12-31T23:59:00Z"),
            _run(SUCCESS, "2026-11-27T05:46:00Z"),
        ],
        _thread(resolved_by="dev", replies=["dev"]),
        author="dev",
    )
    assert cli.main(["gate"]) == 1


def test_the_full_history_carries_the_summary(mocker):
    run = {
        "app": {"slug": "cursor"},
        "name": "Cursor Bugbot",
        "status": "completed",
        "conclusion": "neutral",
        "output": {"title": "Bugbot Review", "summary": FOUND_ONE},
    }
    mocker.patch.object(github, "gh_json", return_value=[{"check_runs": [run]}])
    [sig] = github.signals_for("o/r", "a" * 40, all_runs=True)
    assert sig.summary == FOUND_ONE
    # The latest-runs read carries it too: a cancelled run is recognised there.
    [sig] = github.signals_for("o/r", "a" * 40)
    assert sig.summary == FOUND_ONE


def test_findings_reported_as_failure_can_be_accepted(mocker):
    # Bugbot set to fail on unresolved findings.
    _setup(
        mocker,
        [_run("failure", "2026-11-27T01:13:00Z", FOUND_ONE)],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    assert cli.main(["gate"]) == 0


def test_an_errored_red_review_is_not_greened_by_older_threads(mocker):
    # No count, no thread on this commit: an error, not findings. A thread a
    # maintainer accepted on an earlier commit does not green it.
    _setup(
        mocker,
        [_run("failure", "2026-11-27T01:13:00Z", "Bugbot failed to run.")],
        _thread(resolved_by="maintainer", replies=["maintainer"], commit="0ld"),
    )
    assert cli.main(["gate"]) == 1


def test_under_a_policy_the_findings_and_the_policy_judge_one_snapshot(mocker):
    # A thread deleted between two reads cannot pass one check and miss the
    # other: review threads are read once.
    import test_enforce as te

    _policy_setup(
        mocker,
        NEUTRAL_THEN_CLEAN,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "write"},
    )
    assert cli.main(["gate"]) == 1
    assert github.review_threads.call_count == 1  # type: ignore[attr-defined]


# --- the review must be this pull request's, and its history trustworthy ----


def test_findings_accepted_from_before_a_retarget_stay_red(mocker):
    # Opened against a side branch, Bugbot flags the small delta; retargeted to
    # main; a maintainer accepts. The review saw a different change.
    _setup(
        mocker,
        [_run("neutral", "2026-11-27T01:13:00Z")],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 1
    assert "AI review is from before the base changed" in _gate_comment()


def test_findings_accepted_from_a_review_after_the_retarget_are_green(mocker):
    _setup(
        mocker,
        [_run("neutral", "2026-11-27T04:13:00Z")],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 0


@pytest.mark.parametrize("runs", [cli.RUN_RETENTION_GUARD, cli.RUN_RETENTION_CAP])
def test_a_history_near_githubs_retention_cap_fails_closed(mocker, runs):
    # GitHub keeps at most 1,000 runs of one check per suite: near that, the
    # run that reported findings may already be gone.
    history = [_run(SUCCESS, "2026-11-27T05:46:00Z")] * runs
    _setup(mocker, history)
    assert cli.main(["gate"]) == 1
    assert "near the 1000 GitHub keeps per check" in _gate_comment()


def test_a_history_below_the_cap_is_trusted(mocker):
    _setup(mocker, [_run(SUCCESS, "2026-11-27T05:46:00Z")] * 10)
    assert cli.main(["gate"]) == 0


def test_an_open_outdated_thread_from_an_earlier_commit_does_not_block(mocker):
    # A new head starts fresh: Bugbot's review of this head reported one
    # finding, which a maintainer accepted; an earlier head's finding, open
    # and since outdated, is that commit's business.
    _setup(
        mocker,
        NEUTRAL,
        _thread(resolved_by="maintainer", replies=["maintainer"]),
        dict(_thread(outdated=True, commit="0ld"), id="PRRT_old"),
    )
    assert cli.main(["gate"]) == 0


def test_an_open_thread_on_this_commit_blocks_even_when_outdated(mocker):
    _setup(
        mocker,
        [
            _run(
                "neutral",
                "t1",
                FOUND_ONE.replace("1 potential issue", "2 potential issues"),
            )
        ],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
        dict(_thread(outdated=True), id="PRRT_2"),
    )
    assert cli.main(["gate"]) == 1


# --- Bugbot cancelled a run before reviewing ---------------------------------

# Live "**Result:**" lines of cancelled Bugbot runs (neutral, no Final Result).
CANCELLED = [
    "Bugbot Analysis Progress (6m 51s elapsed)\n\n"
    "✅ Gathered PR context (16s)\n✅ ❌ Run was cancelled (1s)\n\n"
    "**Result:** Bugbot run cancelled because the base branch changed and the "
    "reviewed diff is no longer current\n\nRequest ID: redacted\n",
    "**Result:** Bugbot run cancelled because the review request was cancelled\n",
]


@pytest.mark.parametrize("summary", CANCELLED)
def test_a_cancelled_run_reports_no_findings(summary):
    got = cli._reported_findings(["bugbot"], [_run("neutral", "t", summary)])
    assert (got.count, got.unknown) == (0, False)


@pytest.mark.parametrize("summary", CANCELLED)
def test_a_cancelled_run_then_a_clean_rerun_is_green(mocker, summary):
    _setup(
        mocker,
        [
            _run("neutral", "2026-11-27T01:13:00Z", summary),
            _run(SUCCESS, "2026-11-27T05:46:00Z"),
        ],
    )
    assert cli.main(["gate"]) == 0


@pytest.mark.parametrize("summary", CANCELLED)
def test_a_cancelled_run_then_findings_are_judged_normally(mocker, summary):
    runs = [
        _run("neutral", "2026-11-27T01:13:00Z", summary),
        _run("neutral", "2026-11-27T02:13:00Z"),
    ]
    _setup(mocker, runs, _thread(resolved_by="dev", replies=["dev"]), author="dev")
    assert cli.main(["gate"]) == 1  # the author cannot accept their own
    _setup(mocker, runs, _thread(resolved_by="maintainer", replies=["maintainer"]))
    assert cli.main(["gate"]) == 0


@pytest.mark.parametrize(
    "summary",
    [
        # Cancelled, but for a reason not known: stays not understood.
        "**Result:** Bugbot run cancelled because something else happened\n",
        # The cancel wording, but not on the Result line.
        "Bugbot run cancelled because the review request was cancelled\n",
    ],
)
def test_other_cancellation_wordings_stay_fail_closed(summary):
    assert cli._reported_findings(["bugbot"], [_run("neutral", "t", summary)]).unknown


@pytest.mark.parametrize("summary", CANCELLED)
def test_a_run_cancelled_after_a_retarget_is_not_a_current_review(mocker, summary):
    # Findings on the old base, a maintainer accepted them, the PR was
    # retargeted, and Bugbot's next run was cancelled: it reviewed nothing,
    # so it does not make the old findings current.
    _setup(
        mocker,
        [
            _run("neutral", "2026-11-27T01:13:00Z"),
            _run("neutral", "2026-11-27T04:00:00Z", summary),
        ],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 1
    assert "AI review is from before the base changed" in _gate_comment()


def test_a_review_after_a_retarget_then_a_cancel_is_current(mocker):
    # A real review of the new base, then a cancelled run: the review counts.
    _setup(
        mocker,
        [
            _run("neutral", "2026-11-27T04:00:00Z"),
            _run("neutral", "2026-11-27T05:00:00Z", CANCELLED[1]),
        ],
        _thread(resolved_by="maintainer", replies=["maintainer"]),
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 0


def _latest_and_history(mocker, latest, history):
    mocker.patch.object(
        github,
        "signals_for",
        side_effect=lambda slug, sha, all_runs=False: history if all_runs else latest,
    )


@pytest.mark.parametrize("summary", CANCELLED)
def test_a_cancel_listed_as_the_latest_run_defers_to_the_review_before_it(
    mocker, summary
):
    # GitHub's default listing shows only the cancelled run; the clean review
    # before it is what counts.
    _setup(mocker, [])
    cancel = _run("neutral", "2026-11-27T05:46:00Z", summary)
    clean = _run(SUCCESS, "2026-11-27T05:00:00Z")
    _latest_and_history(mocker, [cancel], [clean, cancel])
    assert cli.main(["gate"]) == 0


@pytest.mark.parametrize("summary", CANCELLED)
def test_only_a_cancelled_run_is_no_review_yet(mocker, summary):
    post = _setup(mocker, [])
    cancel = _run("neutral", "2026-11-27T05:46:00Z", summary)
    _latest_and_history(mocker, [cancel], [cancel])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] != "success"


def test_findings_accepted_then_a_retarget_and_a_cancel_stay_red_until_reviewed(
    mocker,
):
    # Findings before the retarget, a maintainer accepted them, Bugbot's next
    # run was cancelled by the base change: red. A fresh findings run after
    # the change, accepted: green.
    accepted = _thread(resolved_by="maintainer", replies=["maintainer"])
    before = _run("neutral", "2026-11-27T01:13:00Z")
    cancel = _run("neutral", "2026-11-27T04:00:00Z", CANCELLED[0])
    _setup(mocker, [before, cancel], accepted)
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 1
    # Bugbot's review of the new base: nothing new, the accepted one is still
    # there (live wording).
    after = _run(
        "neutral",
        "2026-11-27T04:30:00Z",
        "**Final Result:** Bugbot completed review - no issues found. "
        "1 previously reported issue remain unresolved.",
    )
    _setup(mocker, [before, cancel, after], accepted)
    mocker.patch.object(github, "last_base_change", return_value="2026-11-27T03:00:00Z")
    assert cli.main(["gate"]) == 0


@pytest.mark.parametrize("summary", CANCELLED)
def test_all_required_green_skips_a_cancelled_run_like_decide(summary):
    # The approver's proof uses all_required_green: a clean review, then a
    # cancel, is green there as it is for the gate.
    from aigate.gate import all_required_green

    clean = _run(SUCCESS, "2026-11-27T05:00:00Z")
    cancel = _run("neutral", "2026-11-27T05:46:00Z", summary)
    assert all_required_green(["bugbot"], [clean, cancel]) == (True, [])
    assert all_required_green(["bugbot"], [cancel])[0] is False


# --- Bugbot skipped a head whose change it already reviewed --------------------

# LIVE 2026-12-03 (a pull request rebased onto newer main; another merged main).
SKIPPED = (
    "Bugbot Analysis Progress (8s elapsed)\n\n"
    "✅ Gathered PR context (8s)\n✅ No file changed since the last review (0s)\n\n"
    "**Final Result:** Bugbot skipped this commit because no file changed since "
    "the last review.\n\nRequest ID: redacted\n"
)


def test_a_skip_reports_no_findings():
    got = cli._reported_findings(["bugbot"], [_run("neutral", "t", SKIPPED)])
    assert (got.count, got.unknown) == (0, False)


def test_a_skip_then_a_bugbot_run_review_is_green(mocker):
    # A rebased head: the skip used to poison the commit ("history cannot be trusted"),
    # so the clean review a `bugbot run` asked for afterwards never counted.
    _setup(
        mocker,
        [
            _run("neutral", "2026-12-03T09:50:07Z", SKIPPED),
            _run(SUCCESS, "2026-12-03T10:11:20Z"),
        ],
    )
    assert cli.main(["gate"]) == 0


def test_a_lone_skip_is_no_review_and_says_so(mocker):
    post = _setup(mocker, [])
    skip = _run("neutral", "2026-12-03T09:50:07Z", SKIPPED)
    _latest_and_history(mocker, [skip], [skip])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] != "success"
    assert "skipped this commit" in post.call_args.args[6]
    assert "found issues" not in post.call_args.args[5]


def test_a_skip_then_findings_are_judged_normally(mocker):
    runs = [
        _run("neutral", "2026-12-03T09:50:07Z", SKIPPED),
        _run("neutral", "2026-12-03T10:11:20Z"),
    ]
    _setup(mocker, runs, _thread(resolved_by="dev", replies=["dev"]), author="dev")
    assert cli.main(["gate"]) == 1
    _setup(mocker, runs, _thread(resolved_by="maintainer", replies=["maintainer"]))
    assert cli.main(["gate"]) == 0


def test_a_skip_is_never_green_on_its_own_for_the_approver():
    from aigate.gate import all_required_green

    skip = _run("neutral", "2026-12-03T09:50:07Z", SKIPPED)
    ok, waiting = all_required_green(["bugbot"], [skip])
    assert ok is False and waiting
    clean = _run(SUCCESS, "2026-12-03T10:11:20Z")
    assert all_required_green(["bugbot"], [skip, clean]) == (True, [])


def test_the_skip_wording_from_another_app_is_not_a_skip():
    from aigate.gate import is_no_review, is_skipped

    other = Signal(
        app_slug="someone-else",
        name="Cursor Bugbot",
        conclusion="neutral",
        started_at="t",
        completed_at="t",
        summary=SKIPPED,
    )
    assert not is_no_review(other) and not is_skipped(other)
    assert is_skipped(_run("neutral", "t", SKIPPED))


def _carry_reads(other_pull=False):
    from aigate import carry

    old = "a" * 40
    return carry.Reads(
        signals=lambda sha: (
            [_run(SUCCESS, "2026-12-03T09:00:00Z")] if sha == old else []
        ),
        previous_heads=lambda number, head: [old],
        run_pulls=lambda sha: [frozenset({9})] if other_pull else [frozenset()],
        last_base_change=lambda number: None,
        pull_reviews=lambda number: [],
    )


def test_a_skipped_head_carries_the_clean_review_bugbot_skipped_against(mocker):
    # A rebase or a merge of the base left the change as Bugbot last reviewed
    # it: the earlier head's clean review stands in (aigate.carry).
    post = _setup(mocker, [])
    skip = _run("neutral", "2026-12-03T09:50:07Z", SKIPPED)
    _latest_and_history(mocker, [skip], [skip])
    mocker.patch.object(github, "carry_reads", return_value=_carry_reads())
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"
    assert "which it carries" in post.call_args.args[6]


def test_a_skipped_head_reviewed_for_another_pull_request_still_waits(mocker):
    post = _setup(mocker, [])
    skip = _run("neutral", "2026-12-03T09:50:07Z", SKIPPED)
    _latest_and_history(mocker, [skip], [skip])
    mocker.patch.object(
        github, "carry_reads", return_value=_carry_reads(other_pull=True)
    )
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] != "success"


def test_review_signals_reads_every_run_only_behind_a_cancel(mocker):
    clean = _run(SUCCESS, "2026-11-27T05:00:00Z")
    cancel = _run("neutral", "2026-11-27T05:46:00Z", CANCELLED[0])
    calls = []

    def read(slug, sha, all_runs=False):
        calls.append(all_runs)
        return [clean, cancel] if all_runs else [cancel]

    mocker.patch.object(github, "signals_for", side_effect=read)
    assert github.review_signals("o/r", "a" * 40) == [clean, cancel]
    assert calls == [False, True]
    calls.clear()
    mocker.patch.object(
        github,
        "signals_for",
        side_effect=lambda slug, sha, all_runs=False: calls.append(all_runs) or [clean],
    )
    assert github.review_signals("o/r", "a" * 40) == [clean]
    assert calls == [False]


def test_an_unknown_wording_hidden_by_a_clean_re_run_is_still_reported(mocker, capsys):
    # Bugbot: the latest-only listing shows only the clean re-run; the unknown
    # run in the history keeps the gate red, so it is the one to report.
    cli._REPORTED_WORDINGS.clear()
    _setup(mocker, [], _thread(resolved_by="maintainer", replies=["maintainer"]))
    unknown = _run("neutral", "2026-11-27T01:13:00Z", "Bugbot Review")
    clean = _run(SUCCESS, "2026-11-27T05:46:00Z")
    _latest_and_history(mocker, [clean], [unknown, clean])
    assert cli.main(["gate"]) == 1
    assert "AI review history cannot be trusted" in _gate_comment()
    assert '"event": "bugbot-unknown-wording"' in capsys.readouterr().err


# --- who accepted, for a consumer that acts on the verdict --------------------

PULL = github.PullRef(1, "abc", "main", "2000-01-01T00:00:00Z")


def test_a_green_on_accepted_findings_names_who_accepted_them(mocker):
    _setup(mocker, NEUTRAL, _thread(resolved_by="maintainer", replies=["maintainer"]))
    decision = cli.evaluate("o/r", PULL, "cursor[bot]", human_fallback=False)
    assert decision.outcome == SUCCESS and decision.title == cli.ACCEPTED_TITLE
    assert decision.accepted_by == ("maintainer",)


def test_a_clean_review_names_nobody(mocker):
    _setup(mocker, [_run(SUCCESS, "2026-11-27T05:46:00Z")])
    decision = cli.evaluate("o/r", PULL, "cursor[bot]", human_fallback=False)
    assert decision.outcome == SUCCESS and decision.accepted_by == ()


def test_under_a_policy_the_green_keeps_who_resolved_the_findings(mocker):
    import test_enforce as te

    _policy_setup(
        mocker,
        NEUTRAL,
        _policy_thread(te.AUTHOR, [te.AUTHOR]),
        policy=te.POLICY_NO_SECURITY,
        roles={te.AUTHOR: "maintain"},
    )
    pull = github.PullRef(1, te.HEAD, "main", "2000-01-01T00:00:00Z")
    decision = cli.evaluate("o/r", pull, "cursor[bot]", human_fallback=False)
    assert decision.outcome == SUCCESS and decision.accepted_by == (te.AUTHOR,)
    assert decision.title != cli.ACCEPTED_TITLE


def _reads(payload, roles, *, threads_error=None, role_error=None):
    def review_threads(number):
        if threads_error:
            raise github.GitHubError(threads_error)
        return payload

    def role_name(login):
        if role_error:
            raise github.GitHubError(role_error)
        return roles.get(login)

    return cli.FindingReads(
        history=lambda sha: NEUTRAL,
        review_threads=review_threads,
        role_name=role_name,
        last_base_change=lambda number: None,
    )


def test_the_reads_can_be_passed_in_and_apply_the_same_rule(mocker):
    # No gh read at all: the approver's proof passes its own REST reads.
    gh = [
        mocker.patch.object(github, name, side_effect=AssertionError(name))
        for name in ("signals_for", "review_threads", "repo_role_name")
    ]
    node = _thread(resolved_by="maintainer", replies=["maintainer"])
    judged = cli.judge_reported_findings(
        "o/r",
        PULL,
        ["bugbot"],
        NEUTRAL,
        PULL.created_at,
        decide(["bugbot"], NEUTRAL),
        "cursor[bot]",
        None,
        _reads(_payload(node), {"maintainer": "maintain"}),
    )
    assert judged.greened and judged.decision.accepted_by == ("maintainer",)
    assert not any(m.called for m in gh)
    judged = cli.judge_reported_findings(
        "o/r",
        PULL,
        ["bugbot"],
        NEUTRAL,
        PULL.created_at,
        decide(["bugbot"], NEUTRAL),
        "cursor[bot]",
        None,
        _reads(_payload(node), {"maintainer": "write"}),
    )
    assert not judged.greened and judged.decision.outcome != SUCCESS


def test_a_failed_read_passed_in_is_final_and_red():
    judged = cli.judge_reported_findings(
        "o/r",
        PULL,
        ["bugbot"],
        NEUTRAL,
        PULL.created_at,
        decide(["bugbot"], NEUTRAL),
        "cursor[bot]",
        None,
        _reads({}, {}, threads_error="HTTP 502"),
    )
    assert judged.decision.outcome != SUCCESS and not judged.greened


def test_review_threads_page_through_any_fetch():
    first = _payload(_thread())
    first["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"] = {
        "hasNextPage": True,
        "endCursor": "c1",
    }
    second = _payload(dict(_thread(), id="PRRT_2"))
    asked = []

    def fetch(after):
        asked.append(after)
        return first if after is None else second

    data = github.read_review_threads(fetch, "o/r", 1)
    assert asked == [None, "c1"]
    nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    assert [n["id"] for n in nodes] == ["PRRT_1", "PRRT_2"]
    with pytest.raises(github.GitHubError):
        github.read_review_threads(lambda after: {"errors": ["x"]}, "o/r", 1)


@pytest.mark.parametrize(
    "error,transient",
    [("HTTP 502: Bad Gateway", True), ("HTTP 404: Not Found", False)],
    ids=["failed-read", "no-such-collaborator"],
)
def test_an_unreadable_resolver_role_is_transient_only_when_the_read_failed(
    error, transient
):
    # Every finding replied to and resolved; only the resolver's role is not
    # known. A failed read is retried (transient), never the verdict that the
    # findings stand; a 404 is GitHub's answer and not accepted.
    node = _thread(resolved_by="maintainer", replies=["maintainer"])
    judged = cli.judge_reported_findings(
        "o/r",
        PULL,
        ["bugbot"],
        NEUTRAL,
        PULL.created_at,
        decide(["bugbot"], NEUTRAL),
        "cursor[bot]",
        None,
        _reads(_payload(node), {}, role_error=error),
    )
    assert not judged.greened and judged.decision.outcome != SUCCESS
    assert judged.decision.transient is transient


def test_an_unreadable_role_is_said_apart_and_never_shown_as_access():
    """A failed role read is no statement about the resolver's access."""
    from aigate import threads

    def finding(resolver: str, path: str) -> threads.ObservedFinding:
        return threads.ObservedFinding(
            thread_id=path,
            path=path,
            is_resolved=True,
            is_outdated=False,
            resolved_by_login=resolver,
            author_login="cursor",
            repliers=frozenset({resolver}),
        )

    lines = cli._not_accepted_groups(
        [finding("lead", "a.py"), finding("dev", "b.py")],
        {"lead": cli.ROLE_UNREADABLE, "dev": "write"},
        None,
    )
    body = "\n".join(lines)
    assert "\0" not in body and "unreadable access" not in body
    assert "@dev has write access" in body and "@lead has" not in body
    assert "the resolver's role could not be read (1)" in body
    assert "GitHub did not return the repository role of @lead" in body
    assert body.index("b.py") < body.index("could not be read") < body.index("a.py")
