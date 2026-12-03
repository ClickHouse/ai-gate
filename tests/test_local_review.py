"""Bugbot reposting a local ``/review-bugbot`` verdict instead of reviewing."""

from __future__ import annotations

import pytest

from aigate import carry
from aigate.gate import (
    FAILURE,
    SUCCESS,
    Signal,
    all_required_green,
    bugbot_result,
    decide,
    is_clean,
    is_local_reuse,
    is_no_review,
    is_skipped,
)

# LIVE 2026-12-03: a pull request whose diff its author had reviewed locally.
LOCAL = (
    "Bugbot Analysis Progress (10s elapsed)\n\n"
    "✅ Gathered PR context (8s)\n"
    "✅ Found matching local Bugbot review (0s)\n"
    "✅ Posted local review results (2s)\n\n"
    "**Final Result:** Bugbot reused Local Bugbot review - no issues found! ✅\n\n"
    "Request ID: redacted\n"
)
CLEAN = "**Final Result:** Bugbot completed review - no issues found! ✅\n"


def _run(conclusion, at, summary):
    return Signal(
        app_slug="cursor",
        name="Cursor Bugbot",
        conclusion=conclusion,
        started_at=at,
        completed_at=at,
        summary=summary,
    )


def test_a_clean_local_reuse_is_a_clean_review_not_a_skip():
    run = _run("neutral", "2026-12-03T13:44:08Z", LOCAL)
    assert bugbot_result(LOCAL).kind == "local"
    assert is_local_reuse(run) and is_clean(run)
    assert not is_no_review(run) and not is_skipped(run)


def test_a_clean_local_reuse_passes_the_gate():
    # 2026-12-03, owner decision: a clean local /review-bugbot run counts.
    d = decide(["bugbot"], [_run("neutral", "2026-12-03T13:44:08Z", LOCAL)])
    assert d.outcome == SUCCESS
    assert "local /review-bugbot" in d.summary
    assert not d.findings_on_head


def test_the_approver_takes_a_clean_local_reuse_as_green():
    ok, waiting = all_required_green(
        ["bugbot"], [_run("neutral", "2026-12-03T13:44:08Z", LOCAL)]
    )
    assert ok and waiting == []


@pytest.mark.parametrize(
    "line",
    [
        # Any other local result is not understood, so never clean.
        "**Final Result:** Bugbot reused Local Bugbot review and found 2 potential issues.",
        "**Final Result:** Bugbot reused Local Bugbot review - no issues found!",
        "**Final Result:** Bugbot reused Local Bugbot review",
        "**Final Result:** Bugbot reused Local Bugbot review - no issues found! ✅ but",
    ],
)
def test_only_the_exact_clean_local_sentence_counts(line):
    run = _run("neutral", "2026-12-03T13:44:08Z", line + "\n")
    assert not is_clean(run) and not is_local_reuse(run)
    assert decide(["bugbot"], [run]).outcome == FAILURE


def test_the_clean_local_line_must_be_the_last_result_line():
    # An earlier clean local line, then a red result: the last one decides.
    summary = (
        LOCAL
        + "**Final Result:** Bugbot completed review and found 1 potential issue.\n"
    )
    run = _run("neutral", "2026-12-03T13:44:08Z", summary)
    assert not is_clean(run) and decide(["bugbot"], [run]).outcome == FAILURE


def test_another_apps_run_in_the_same_words_is_not_bugbot():
    run = Signal(
        app_slug="someone",
        name="Cursor Bugbot",
        conclusion="neutral",
        started_at="t",
        completed_at="t",
        summary=LOCAL,
    )
    assert not is_clean(run) and not is_local_reuse(run)


def test_a_newer_red_server_review_beats_an_older_clean_local_one():
    runs = [
        _run("neutral", "2026-12-03T13:44:08Z", LOCAL),
        _run(
            "neutral",
            "2026-12-03T14:10:00Z",
            "**Final Result:** Bugbot completed review and found 1 potential issue.\n",
        ),
    ]
    assert decide(["bugbot"], runs).outcome == FAILURE
    assert all_required_green(["bugbot"], runs)[0] is False


def test_a_server_review_after_a_local_reuse_decides():
    runs = [
        _run("neutral", "2026-12-03T13:44:08Z", LOCAL),
        _run("success", "2026-12-03T14:10:00Z", CLEAN),
    ]
    assert decide(["bugbot"], runs).outcome == SUCCESS
    assert all_required_green(["bugbot"], runs)[0] is True


def test_a_local_reuse_on_the_head_is_not_a_skip_to_carry_over():
    # The carry answers Bugbot's skip ("no file changed"); a clean local
    # reuse is a review in its own right.
    assert not carry.skipped_only([_run("neutral", "2026-12-03T13:44:08Z", LOCAL)])


def test_a_clean_local_review_on_an_earlier_head_can_be_carried():
    head, old = "h" * 40, "a" * 40
    reads = carry.Reads(
        signals=lambda sha: (
            [_run("neutral", "2026-12-03T09:00:00Z", LOCAL)] if sha == old else []
        ),
        previous_heads=lambda number, h: [old],
        run_pulls=lambda sha: [frozenset({7})],
        last_base_change=lambda number: None,
        pull_reviews=lambda number: [("2026-12-03T09:00:05Z", True)],
    )
    skip = _run(
        "neutral",
        "2026-12-03T10:00:00Z",
        "**Final Result:** Bugbot skipped this commit because no file changed "
        "since the last review.\n",
    )
    got = carry.carried_review(
        reads,
        number=7,
        head=head,
        opened_at="2026-12-03T08:00:00Z",
        required=["bugbot"],
        signals=[skip],
    )
    assert got is not None and got.from_head == old


def test_a_local_reuse_reports_no_findings_in_the_history():
    from aigate.cli import _reported_findings

    got = _reported_findings(
        ["bugbot"], [_run("neutral", "2026-12-03T13:44:08Z", LOCAL)]
    )
    assert got.count == 0 and not got.unknown


# --- an unknown wording is reported (gate.UNKNOWN_WORDING_EVENT) -------------

REWORDED = "**Final Result:** Bugbot finished: nothing to report.\n"


def test_an_unknown_wording_is_listed_once_and_fails_closed():
    from aigate.gate import unknown_result_lines

    runs = [
        _run("neutral", "2026-12-03T13:00:00Z", REWORDED),
        _run("neutral", "2026-12-03T13:05:00Z", REWORDED),
        _run("neutral", "2026-12-03T13:06:00Z", "no result line at all"),
        _run("neutral", "2026-12-03T13:07:00Z", LOCAL),
        _run("success", "2026-12-03T13:08:00Z", CLEAN),
    ]
    assert unknown_result_lines(runs) == [
        "**Final Result:** Bugbot finished: nothing to report.",
        "(no result line)",
    ]
    assert decide(["bugbot"], runs[:1]).outcome == FAILURE


def test_a_pending_run_or_another_apps_run_is_not_reported():
    from aigate.gate import unknown_result_lines

    pending = Signal(
        app_slug="cursor",
        name="Cursor Bugbot",
        conclusion="pending",
        started_at="t",
        completed_at=None,
        summary=None,
    )
    other = Signal(
        app_slug="someone",
        name="Cursor Bugbot",
        conclusion="neutral",
        started_at="t",
        completed_at="t",
        summary=REWORDED,
    )
    assert unknown_result_lines([pending, other]) == []


def test_the_gate_prints_one_event_line_per_sentence(capsys):
    import json

    from aigate import cli

    cli._REPORTED_WORDINGS.clear()
    runs = [_run("neutral", "2026-12-03T13:00:00Z", REWORDED)]
    cli._report_unknown_wordings("o/r", 7, runs)
    cli._report_unknown_wordings("o/r", 7, runs)
    lines = [x for x in capsys.readouterr().err.splitlines() if x.strip()]
    assert [json.loads(x) for x in lines] == [
        {
            "event": "bugbot-unknown-wording",
            "repo": "o/r",
            "pr": 7,
            "line": "**Final Result:** Bugbot finished: nothing to report.",
        }
    ]


@pytest.mark.parametrize(
    "body,clean",
    [
        (
            "<!-- BUGBOT_REVIEW -->\nCurrent version of PR was reviewed by "
            "/review-bugbot on Dec 2, 18:27 GMT+1. It flagged 0 findings.\n\n"
            "<sup>Bugbot on commit `77debf5` is skipped.</sup>",
            True,
        ),
        (
            "<!-- BUGBOT_REVIEW -->\nCurrent version of PR was reviewed by "
            "/review-bugbot on Dec 2, 18:27 GMT+1. It flagged 2 findings.",
            False,
        ),
        (
            "<!-- BUGBOT_REVIEW -->\nSomething else. It flagged 0 findings.",
            False,
        ),
    ],
)
def test_bugbots_pull_request_review_of_a_local_run(body, clean):
    from aigate import github
    from aigate.reviewers import REVIEWERS

    review = {"user": {"login": "cursor[bot]"}, "body": body, "submitted_at": "t"}
    assert github.bugbot_reviews_from([[review]], REVIEWERS["bugbot"]) == [("t", clean)]
