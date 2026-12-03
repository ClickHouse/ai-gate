"""Bugbot reposting a local ``/review-bugbot`` verdict instead of reviewing."""

from __future__ import annotations

from aigate import carry
from aigate.gate import (
    FAILURE,
    SUCCESS,
    Signal,
    all_required_green,
    bugbot_result,
    decide,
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


def test_a_local_reuse_is_no_review_and_no_skip():
    run = _run("neutral", "2026-12-03T13:44:08Z", LOCAL)
    assert bugbot_result(LOCAL).kind == "local"
    assert is_local_reuse(run) and is_no_review(run) and not is_skipped(run)


def test_a_local_reuse_is_red_with_the_ways_out_not_found_issues():
    d = decide(["bugbot"], [_run("neutral", "2026-12-03T13:44:08Z", LOCAL)])
    assert d.outcome == FAILURE
    assert d.title == "Cursor Bugbot reused a local review"
    assert "found issues" not in d.title and "/review-bugbot" in d.summary
    assert "Push a small real change" in d.summary and "/ai-gate check" in d.summary
    assert not d.findings_on_head and not d.findings_only


def test_a_server_review_after_a_local_reuse_decides():
    runs = [
        _run("neutral", "2026-12-03T13:44:08Z", LOCAL),
        _run("success", "2026-12-03T14:10:00Z", CLEAN),
    ]
    assert decide(["bugbot"], runs).outcome == SUCCESS
    assert all_required_green(["bugbot"], runs)[0] is True


def test_the_approver_does_not_take_a_local_reuse_as_green():
    ok, waiting = all_required_green(
        ["bugbot"], [_run("neutral", "2026-12-03T13:44:08Z", LOCAL)]
    )
    assert not ok and waiting == ["Cursor Bugbot (missing)"]


def test_a_local_reuse_never_carries_an_earlier_review():
    # The carry answers Bugbot's skip ("no file changed"), not a local verdict.
    assert not carry.skipped_only([_run("neutral", "2026-12-03T13:44:08Z", LOCAL)])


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
