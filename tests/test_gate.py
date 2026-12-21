from __future__ import annotations

from aigate.gate import (
    BUGBOT_RERUN_COMMENT,
    FAILURE,
    FIX_FINDINGS_STEP,
    PENDING,
    SUCCESS,
    TOO_LARGE_STEP,
    Signal,
    all_required_green,
    decide,
    is_clean,
    unknown_result_lines,
)
from aigate.reviewers import REVIEWERS, Reviewer

BUGBOT = REVIEWERS["bugbot"].app_slug
BUGBOT_NAME = REVIEWERS["bugbot"].check_name


def bugbot(
    conclusion: str | None,
    *,
    name: str = BUGBOT_NAME,
    slug: str | None = BUGBOT,
    at: str | None = "2026-10-16T00:00:00Z",
) -> Signal:
    return Signal(app_slug=slug, name=name, conclusion=conclusion, completed_at=at)


def test_success_that_failed_to_post_is_not_a_clean_pass():
    summary = "**Final Result:** Bugbot completed review but failed to post 1 issue.\n"
    run = Signal(
        app_slug=BUGBOT,
        name=BUGBOT_NAME,
        conclusion=SUCCESS,
        summary=summary,
        completed_at="2026-12-18T16:00:33Z",
    )
    assert not is_clean(run)
    ok, waiting = all_required_green(["bugbot"], [run])
    assert ok is False and waiting
    decision = decide(["bugbot"], [run])
    assert decision.outcome == FAILURE and decision.findings_only


def test_too_large_is_not_clean_not_findings_and_not_a_rerun():
    # LIVE 2026-12-21: over Bugbot's size limit it reviews nothing (neutral).
    summary = (
        "**Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW -->\n"
        "This PR is too large for Bugbot to review.\n"
    )
    run = Signal(
        app_slug=BUGBOT,
        name=BUGBOT_NAME,
        conclusion="neutral",
        summary=summary,
        completed_at="2026-12-21T04:33:07Z",
    )
    assert not is_clean(run)
    assert unknown_result_lines([run]) == []
    d = decide(["bugbot"], [run])
    assert d.outcome == FAILURE
    assert d.title == "Too large for AI review"
    assert "size limit" in d.summary
    assert TOO_LARGE_STEP in d.summary
    assert FIX_FINDINGS_STEP not in d.summary
    assert BUGBOT_RERUN_COMMENT not in d.summary
    assert not d.findings_on_head and not d.findings_only


def test_too_large_marker_from_another_app_is_not_bugbot():
    run = Signal(
        app_slug="someone-else",
        name=BUGBOT_NAME,
        conclusion=SUCCESS,
        summary="**Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW -->\n",
        completed_at="2026-12-21T04:33:07Z",
    )
    assert decide(["bugbot"], [run]).outcome != SUCCESS


def test_clean_bugbot_success_passes():
    d = decide(["bugbot"], [bugbot(SUCCESS)])
    assert d.outcome == SUCCESS
    assert d.ok


def test_no_signal_is_pending_not_failure():
    # Bugbot has not posted yet; the gate re-runs when its check completes.
    d = decide(["bugbot"], [])
    assert d.outcome == PENDING
    assert not d.ok


def test_in_progress_is_pending():
    d = decide(["bugbot"], [bugbot(PENDING)])
    assert d.outcome == PENDING


def test_neutral_does_not_pass_under_clean_strictness():
    # Bugbot concludes "neutral" when it found issues.
    d = decide(["bugbot"], [bugbot("neutral")])
    assert d.outcome == FAILURE


def test_failure_fails():
    assert decide(["bugbot"], [bugbot("failure")]).outcome == FAILURE


def test_forged_check_from_another_app_does_not_satisfy_the_gate():
    # Any workflow or app can post a green check named "Cursor Bugbot".
    # Matching on the posting app ignores it.
    forged = Signal(
        app_slug="github-actions",  # NOT Cursor's app
        name=BUGBOT_NAME,  # identical display name
        conclusion=SUCCESS,
        completed_at="2026-10-16T00:00:00Z",
    )
    d = decide(["bugbot"], [forged])
    assert d.outcome == PENDING
    assert not d.ok


def test_a_human_approval_does_not_satisfy_the_gate():
    # A human review is not a signal from Bugbot's app.
    d = decide(["bugbot"], [Signal(app_slug=None, name="review", conclusion=SUCCESS)])
    assert d.outcome == PENDING


def test_latest_signal_wins_over_a_stale_one():
    # A stale neutral followed by a newer success passes; the reverse fails.
    stale_neutral = bugbot("neutral", at="2026-10-16T00:00:00Z")
    fresh_success = bugbot(SUCCESS, at="2026-10-16T01:00:00Z")
    assert decide(["bugbot"], [stale_neutral, fresh_success]).outcome == SUCCESS
    assert decide(["bugbot"], [fresh_success, stale_neutral]).outcome == SUCCESS

    stale_success = bugbot(SUCCESS, at="2026-10-16T00:00:00Z")
    fresh_neutral = bugbot("neutral", at="2026-10-16T01:00:00Z")
    assert decide(["bugbot"], [stale_success, fresh_neutral]).outcome == FAILURE


def test_a_failure_outranks_a_pending_when_both_required():
    # One reviewer failed and one is still running: report the failure.
    r = REVIEWERS
    try:
        r["_t_pass"] = r["bugbot"].__class__(
            "_t_pass", "T-Pass", "t-pass-app", "T Pass"
        )
        r["_t_fail"] = r["bugbot"].__class__(
            "_t_fail", "T-Fail", "t-fail-app", "T Fail"
        )
        signals = [
            Signal(app_slug="t-fail-app", name="T Fail", conclusion="failure"),
            # _t_pass posts nothing yet -> would be pending on its own
        ]
        assert decide(["_t_pass", "_t_fail"], signals).outcome == FAILURE
    finally:
        r.pop("_t_pass", None)
        r.pop("_t_fail", None)


def test_summary_lists_what_passed_and_what_blocked():
    d = decide(["bugbot"], [bugbot("neutral")])
    assert "Cursor Bugbot" in d.summary
    assert "neutral" in d.summary


# --- every non-green verdict says what to do next ------------------------------


def test_findings_say_found_issues_not_neutral_jargon():
    d = decide(["bugbot"], [bugbot("neutral")])
    assert d.title == "Cursor Bugbot found issues"
    assert "found issues that are not resolved" in d.summary
    assert "**What to do:**" in d.summary
    assert "Fix the findings and push" in d.summary


def test_a_cancelled_review_says_how_to_ask_for_a_new_one():
    d = decide(["bugbot"], [bugbot("cancelled")])
    assert d.outcome == FAILURE
    assert "was cancelled" in d.summary
    assert "`bugbot run`" in d.summary
    assert "Fix the findings" not in d.summary


def test_a_missing_review_says_how_to_trigger_one():
    d = decide(["bugbot"], [])
    assert "has not posted a review" in d.summary
    assert "`bugbot run`" in d.summary
    assert "not enabled for this repository" in d.summary


class TestAllRequiredGreen:
    """The yes/no the approver's proof step and backstop use: same rule as decide()."""

    def _polyglot(self):
        return Reviewer("polyglot", "Polyglot", "polyglot-ai", "Polyglot review")

    def _signal(self, rv, conclusion, completed_at="2026-01-01T00:00:00Z"):
        return Signal(
            app_slug=rv.app_slug,
            name=rv.check_name,
            conclusion=conclusion,
            completed_at=None if conclusion == PENDING else completed_at,
        )

    def test_one_reviewer_green(self):
        bugbot = REVIEWERS["bugbot"]
        assert all_required_green(["bugbot"], [self._signal(bugbot, SUCCESS)]) == (
            True,
            [],
        )

    def test_missing_pending_and_failed_are_named(self, mocker):
        mocker.patch.dict(REVIEWERS, {"polyglot": self._polyglot()})
        bugbot, poly = REVIEWERS["bugbot"], REVIEWERS["polyglot"]
        assert all_required_green(["bugbot", "polyglot"], []) == (
            False,
            ["Cursor Bugbot (missing)", "Polyglot (missing)"],
        )
        ok, waiting = all_required_green(
            ["bugbot", "polyglot"],
            [self._signal(bugbot, SUCCESS), self._signal(poly, PENDING)],
        )
        assert (ok, waiting) == (False, ["Polyglot (pending)"])
        ok, waiting = all_required_green(
            ["bugbot", "polyglot"],
            [self._signal(bugbot, "neutral"), self._signal(poly, SUCCESS)],
        )
        assert (ok, waiting) == (False, ["Cursor Bugbot (neutral)"])

    def test_both_green_is_green(self, mocker):
        mocker.patch.dict(REVIEWERS, {"polyglot": self._polyglot()})
        bugbot, poly = REVIEWERS["bugbot"], REVIEWERS["polyglot"]
        assert all_required_green(
            ["bugbot", "polyglot"],
            [self._signal(bugbot, SUCCESS), self._signal(poly, SUCCESS)],
        ) == (True, [])

    def test_the_latest_completed_run_decides_like_decide(self):
        bugbot = REVIEWERS["bugbot"]
        signals = [
            self._signal(bugbot, "neutral", "2026-01-01T00:00:00Z"),
            self._signal(bugbot, SUCCESS, "2026-01-02T00:00:00Z"),  # the re-run
        ]
        assert all_required_green(["bugbot"], signals) == (True, [])
        assert decide(["bugbot"], signals).outcome == SUCCESS
        signals.append(self._signal(bugbot, PENDING))  # a run in progress
        assert all_required_green(["bugbot"], signals)[0] is False
        assert decide(["bugbot"], signals).outcome == PENDING

    def test_a_check_from_an_unregistered_app_counts_for_nothing(self):
        forged = Signal(
            app_slug="some-other-app", name="Cursor Bugbot", conclusion=SUCCESS
        )
        assert all_required_green(["bugbot"], [forged]) == (
            False,
            ["Cursor Bugbot (missing)"],
        )


def test_a_failure_verdict_gets_the_findings_guidance_not_a_rerun():
    d = decide(["bugbot"], [bugbot("failure")])
    assert FIX_FINDINGS_STEP in d.summary
    assert BUGBOT_RERUN_COMMENT not in d.summary
