"""The gate decision from the required reviewers and the commit's check runs.

A reviewer passes only when its latest check run on the head commit concluded
``success``. For Cursor Bugbot, ``neutral`` means it found issues and does not
pass. Outcomes:

* ``success``: every required reviewer passed.
* ``pending``: nothing failed, but a reviewer has not completed yet.
* ``failure``: a required reviewer completed with a non-success result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .reviewers import REVIEWERS, Reviewer

Outcome = Literal["success", "pending", "failure"]
SUCCESS: Outcome = "success"
PENDING: Outcome = "pending"
FAILURE: Outcome = "failure"


@dataclass(frozen=True)
class Signal:
    """One reviewer check run on the head commit.

    ``conclusion`` is ``success``, ``pending`` (not yet completed), or the raw
    non-success conclusion. ``app_slug`` is the posting GitHub App, which is
    what the gate trusts.
    """

    app_slug: str | None
    name: str
    conclusion: str | None
    completed_at: str | None = None
    started_at: str | None = None
    # The posting App's numeric id, where the source reports it. A reviewer
    # that pins ``app_id`` never matches a signal without one.
    app_id: int | None = None
    # The run's ``output.summary``, where Cursor Bugbot states how many issues
    # it found (a cancelled run says so there).
    summary: str | None = None


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    title: str
    summary: str
    # Whether a caller waiting in-run should keep polling, because the missing
    # signal (a review or an approval) could still arrive. Defaults to
    # outcome == PENDING; escalation sets it for a failure that only a pending
    # approval would clear.
    retryable: bool | None = None
    # True when a GitHub read failed, rather than the pull request or its
    # config, so a consumer can retry instead of treating it as a verdict.
    transient: bool = False
    # False when re-running cannot change the verdict, so no re-run link is shown.
    rerun_helps: bool = True
    # True when SUCCESS came from a qualifying human approval standing in for a
    # missing or failed AI review, so the pull request comment can say so.
    via_human_fallback: bool = False
    # True when the only thing missing is GitHub's commit search catching up
    # with a new head: a consumer can retry in a few minutes.
    not_indexed: bool = False
    # True when a required reviewer reported findings (``neutral``) in any of
    # its runs on this commit, even if a later run on the same commit passed:
    # a re-run without a push must not make the findings go away.
    findings_on_head: bool = False
    # True for a FAILURE whose only cause may be reported findings: every
    # failed reviewer concluded ``neutral`` or ``failure`` and none is still
    # running. Accepted findings on the commit's threads can then green it
    # (``cli``); with no thread to judge it stays red.
    findings_only: bool = False
    # Who answered and resolved the reported findings a SUCCESS stands on,
    # when it stands on accepted findings rather than a clean review
    # (``cli._with_accepted_findings``), so a consumer can name them.
    accepted_by: tuple[str, ...] = ()
    # Findings on the current code that were still open or not accepted when
    # this verdict was reached. None when that was not counted. A human
    # approval that overrides them names this count.
    findings_outstanding: int | None = None
    # True when ``require_human`` withheld a green AI review because a changed
    # path is CODEOWNERS-covered. Upstream evidence and the approver's own
    # APPROVE must not clear it; a person's approval clears the gate check.
    codeowners_hold: bool = False

    def __post_init__(self) -> None:
        if self.retryable is None:
            object.__setattr__(self, "retryable", self.outcome == PENDING)

    @property
    def ok(self) -> bool:
        return self.outcome == SUCCESS


def _latest(signals: list[Signal]) -> Signal:
    # A reviewer may post several runs on one commit. The most recently
    # completed one wins; a run still in progress (no completed_at) only counts
    # when nothing has completed yet.
    return max(signals, key=lambda s: s.completed_at or "")


# Non-success check conclusions in plain words (for Bugbot, ``neutral`` means
# it found issues).
_CONCLUSION_MEANING = {
    "neutral": "found issues that are not resolved",
    "failure": "reported a failure",
    "cancelled": "was cancelled before it finished",
    "timed_out": "timed out before it finished",
    "skipped": "skipped this commit",
    "action_required": "needs action in its own app before it can review",
    "stale": "went stale before it finished",
}

# Top-level pull request comment (not a thread reply) that re-runs Bugbot.
BUGBOT_RERUN_COMMENT = "bugbot run"

FIX_FINDINGS_STEP = (
    "Fix the findings and push. The reviewer re-reviews the new commit and the "
    "gate re-runs by itself."
)

TOO_LARGE_STEP = (
    "Split the change into smaller pull requests, each of which the reviewer "
    "can review."
)


# What a Cursor Bugbot run's check summary says it did, from its LAST result
# line: "**Final Result:** ..." when it reviewed, "**Result:** ..." when it was
# cancelled first. Each pattern is one whole line (no match crosses a newline),
# and only the last result line counts, so text elsewhere in the summary, or an
# earlier result line, cannot change what the run is taken to have done.
# Live wordings:
#   **Final Result:** Bugbot completed review and found 1 potential issue.
#   **Final Result:** Bugbot completed review and found 2 potential issues. 3
#     previously reported issues remain unresolved.   (one line)
#   **Final Result:** Bugbot completed review - no issues found. 1 previously
#     reported issue remain unresolved.               (one line)
#   **Final Result:** Bugbot completed review - no new issues found. 1
#     previously reported issue remain unresolved.    (one line, 2026-12-01)
#   **Result:** Bugbot run cancelled because the base branch changed and the
#     reviewed diff is no longer current              (one line)
#   **Result:** Bugbot run cancelled because the review request was cancelled
#   **Final Result:** Bugbot completed review - no issues found! ✅
#                                                     (2026-12-03)
#   **Final Result:** Bugbot skipped this commit because no file changed since
#     the last review.                                (one line, 2026-12-03)
#   **Final Result:** Bugbot reused Local Bugbot review - no issues found! ✅
#                                                     (2026-12-03)
#   **Final Result:** Bugbot completed review but failed to post 1 issue.
#                                                     (2026-12-18)
#   **Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW -->   (2026-12-21)
# Anything else is not understood.
_RESULT_LINE = re.compile(r"^[ \t]*\*\*(Final Result|Result):\*\*[ \t]*(.*?)[ \t]*$")
_CARRIED = r"(?: [0-9]+ previously reported issues? remains? unresolved\.)?"
_FOUND_LINE = re.compile(
    r"Bugbot completed review and found ([0-9]+) potential issues?\." + _CARRIED
)
_NONE_LINE = re.compile(
    r"Bugbot completed review - no (?:new )?issues found(?:\.|! ✅)" + _CARRIED
)
# Bugbot reviews a pull request's own change: after a rebase or a merge of the
# base that leaves it unchanged, it skips the new head (neutral) and never
# reviews it by itself. A skip reviewed nothing, like a cancel: it is no
# review of this commit, never findings, and never poisons the commit's
# history, so a ``bugbot run`` review afterwards decides.
_SKIP_LINE = re.compile(
    r"Bugbot skipped this commit because no file changed since the last review\.?"
)
# A local ``/review-bugbot`` run (in the author's own Cursor session) of the
# same diff: Bugbot reposts its verdict on the commit as ``neutral`` instead of
# reviewing it, and ``bugbot run`` reposts it again. A clean one counts as a
# clean Bugbot review (``is_clean``): Cursor's App posts it and matches it to
# this exact diff. The local run's model and settings are the author's, and
# they can repeat it; that is accepted (2026-12-03). Only this clean wording
# counts; any other local result is not understood, so not clean.
_LOCAL_LINE = re.compile(
    r"Bugbot reused Local Bugbot review - no issues found(?:\.|! ✅)"
)
# The review finished and named how many issues it could not post (live
# 2026-12-18, one issue; the plural is the same sentence). The check concludes
# neutral and no thread is created. That is findings (``unposted``): a later
# clean run of the same commit does not clear them (aigate.cli). A count of 0
# is not this sentence. A clean line with this text added on stays unknown.
_UNPOSTED_LINE = re.compile(
    r"Bugbot completed review but failed to post ([1-9][0-9]*) issues?\."
)
# "a new commit was pushed to the PR": live 2026-12-01 (a push 15 s into the
# review). Unknown, it poisoned that commit's history: a force-push back to it
# stayed red after a clean re-run.
_CANCEL_LINE = re.compile(
    r"Bugbot run cancelled because (?:the base branch changed and the reviewed "
    r"diff is no longer current|the review request was cancelled"
    r"|a new commit was pushed to the PR)\.?"
)

# The diff is over Bugbot's size limit (live 2026-12-21, neutral, a 37k-line
# change): it reviewed nothing and says so with this marker as the whole
# result line, the reason on the next. That is ``too_large``: never clean and
# never findings (no thread, no count). It is not a no-review either: a
# ``bugbot run`` of the same diff hits the same limit, so the gate does not
# wait for one. A person's approval of the commit stands in, as for any
# review that is not clean.
_TOO_LARGE_LINE = "<!-- BUGBOT_TOO_LARGE_TO_REVIEW -->"


@dataclass(frozen=True)
class BugbotResult:
    """What a Bugbot run's summary says: ``kind`` is ``found`` (``count`` new
    findings), ``unposted`` (``count`` findings it failed to post), ``none``
    (no new ones), ``cancelled``, ``skipped`` or ``local`` (no review,
    ``NO_REVIEW``), ``too_large`` (over Bugbot's size limit) or ``unknown``."""

    kind: str
    count: int = 0


def bugbot_result(summary: str | None) -> BugbotResult:
    """Read a Bugbot summary's last result line, matched whole (see above)."""
    last: tuple[str, str] | None = None
    for line in (summary or "").splitlines():
        if m := _RESULT_LINE.match(line):
            last = (m.group(1), m.group(2))
    if last is None:
        return BugbotResult("unknown")
    label, text = last
    if label == "Final Result":
        if m := _FOUND_LINE.fullmatch(text):
            return BugbotResult("found", int(m.group(1)))
        if m := _UNPOSTED_LINE.fullmatch(text):
            return BugbotResult("unposted", int(m.group(1)))
        if _NONE_LINE.fullmatch(text):
            return BugbotResult("none")
        if _SKIP_LINE.fullmatch(text):
            return BugbotResult("skipped")
        if _LOCAL_LINE.fullmatch(text):
            return BugbotResult("local")
    elif _CANCEL_LINE.fullmatch(text):
        return BugbotResult("cancelled")
    elif text == _TOO_LARGE_LINE:
        return BugbotResult("too_large")
    return BugbotResult("unknown")


# The log event for a Bugbot run in a wording the gate does not know
# (unknown_result_lines). The approver's alarm counts it and quotes the line
# (alarm_catalog.UNKNOWN_WORDING), so a reworded sentence is added the same
# day, not found from a stuck pull request.
UNKNOWN_WORDING_EVENT = "bugbot-unknown-wording"


def unknown_result_lines(signals: list[Signal]) -> list[str]:
    """The distinct result lines of finished Bugbot runs that ``bugbot_result``
    does not know, as Bugbot wrote them (``(no result line)`` when there is
    none). Such a run is never green or a no-review: it counts as what its
    conclusion says, so a new wording fails closed, and this says which."""
    out: list[str] = []
    for s in signals:
        if not is_reviewer_run(s, REVIEWERS["bugbot"]) or not s.completed_at:
            continue
        if (
            s.conclusion in (None, PENDING)
            or bugbot_result(s.summary).kind != "unknown"
        ):
            continue
        last = "(no result line)"
        for line in (s.summary or "").splitlines():
            if _RESULT_LINE.match(line):
                last = line.strip()
        if last not in out:
            out.append(last)
    return out


# Result kinds of a run that reviewed nothing.
NO_REVIEW = frozenset({"cancelled", "skipped"})


def is_no_review(signal: Signal) -> bool:
    """Whether the run is one Bugbot cancelled before reviewing, or skipped.

    Bugbot's own runs only (its App and check name): the wording means
    nothing in another reviewer's summary. Only a run whose summary is known
    can be recognised; any other run counts as what its conclusion says.
    """
    return (
        is_reviewer_run(signal, REVIEWERS["bugbot"])
        and bool(signal.summary)
        and bugbot_result(signal.summary).kind in NO_REVIEW
    )


def is_skipped(signal: Signal) -> bool:
    """Whether the run is a Bugbot skip: the change is unchanged since its last
    review, so it will not review this commit unless asked (``bugbot run``)."""
    return is_no_review(signal) and bugbot_result(signal.summary).kind == "skipped"


def is_local_reuse(signal: Signal) -> bool:
    """Whether the run reposts a clean local ``/review-bugbot`` verdict."""
    return (
        is_reviewer_run(signal, REVIEWERS["bugbot"])
        and bool(signal.summary)
        and bugbot_result(signal.summary).kind == "local"
    )


def failed_to_post(signal: Signal) -> bool:
    """Whether Bugbot says it found issues and did not post them.

    The sentence is a stated count with no thread. GitHub's conclusion does
    not change that: a ``success`` that says this is not a clean pass, and a
    later clean run of the same commit does not clear it.
    """
    return (
        is_reviewer_run(signal, REVIEWERS["bugbot"])
        and bool(signal.summary)
        and bugbot_result(signal.summary).kind == "unposted"
    )


def is_too_large(signal: Signal) -> bool:
    """Whether Bugbot says the diff is over its size limit: it reviewed
    nothing, so the run is neither clean nor findings."""
    return (
        is_reviewer_run(signal, REVIEWERS["bugbot"])
        and bool(signal.summary)
        and bugbot_result(signal.summary).kind == "too_large"
    )


def is_clean(signal: Signal) -> bool:
    """Whether a reviewer's run is a clean pass: ``success``, or Bugbot
    reposting a clean local review of this diff (``neutral`` on GitHub).

    A ``success`` whose summary says Bugbot failed to post findings is not
    clean. The review named issues and left no thread for them.
    """
    if is_local_reuse(signal):
        return True
    if signal.conclusion != SUCCESS:
        return False
    return not failed_to_post(signal)


def is_reviewer_run(signal: Signal, reviewer: Reviewer) -> bool:
    """Return True if ``signal`` is ``reviewer``'s review check.

    The posting app is the identity. The name then picks the review check out of
    the app's checks: Cursor's app also posts ``Cursor Bugbot Autofix``, which
    reports ``success`` without reviewing anything.
    """
    return (
        signal.app_slug == reviewer.app_slug
        and signal.name == reviewer.check_name
        and (reviewer.app_id is None or signal.app_id == reviewer.app_id)
    )


def all_required_green(
    required: list[str], signals: list[Signal]
) -> tuple[bool, list[str]]:
    """Return ``(every required reviewer is green, what is still waiting)``.

    The same rule ``decide`` applies, as a pure yes/no for callers that must
    not spend anything until the gate COULD be green (the approver's proof
    step and its backstop): for each required reviewer, its runs on the head
    are picked by :func:`is_reviewer_run`, a run still in progress means
    waiting, and otherwise the most recently completed run decides. The
    waiting list names each reviewer that is not green with why, e.g.
    ``Cursor Bugbot (pending)`` or ``Polyglot (failure)``; a reviewer with no
    run at all is ``(missing)``. Empty when the first element is True.
    """
    waiting: list[str] = []
    for key in required:
        rv = REVIEWERS[key]
        # Like ``decide``: a run cancelled before it reviewed is no review.
        mine = [s for s in signals if is_reviewer_run(s, rv) and not is_no_review(s)]
        if not mine:
            waiting.append(f"{rv.label} (missing)")
        elif any(s.conclusion == PENDING for s in mine):
            waiting.append(f"{rv.label} (pending)")
        elif not is_clean(latest := _latest(mine)):
            waiting.append(f"{rv.label} ({latest.conclusion or 'unknown'})")
    return not waiting, waiting


def decide(
    required: list[str],
    signals: list[Signal],
    *,
    earlier: list[Signal] | tuple[Signal, ...] = (),
) -> Decision:
    """Decide the gate for ``required`` reviewers given the commit's ``signals``.

    A signal counts only if :func:`is_reviewer_run` matches it. ``earlier`` are
    reviewer runs on this commit that started before the pull request was
    opened, so they reviewed some other pull request; they never count, but
    are named in the summary. Every non-green summary ends with what the author
    can do next.
    """
    passed: list[str] = []
    waiting: list[str] = []
    failed: list[str] = []
    failed_labels: list[str] = []
    found_issues = False
    findings_on_head = False
    only_findings = True
    too_large = False

    for key in required:
        rv = REVIEWERS[key]
        # A run cancelled before it reviewed, or a skip, is no review at all.
        mine = [s for s in signals if is_reviewer_run(s, rv) and not is_no_review(s)]
        if not mine:
            if any(is_reviewer_run(s, rv) and is_skipped(s) for s in signals):
                waiting.append(
                    f"{rv.label} skipped this commit: the pull request's change is "
                    f"the same as when it last reviewed (a rebase or a merge of the "
                    f"base), and it does not review a skipped commit by itself."
                )
            elif any(is_reviewer_run(s, rv) for s in earlier):
                waiting.append(
                    f"{rv.label}'s review on this commit is from before this pull "
                    f"request was opened or its base last changed, so it reviewed a "
                    f"different change."
                )
            else:
                waiting.append(
                    f"{rv.label} has not posted a review on this commit yet."
                )
            continue
        latest = _latest(mine)
        # Findings are threads: only a reviewer that posts them has any. A
        # conclusion-only reviewer's red is its verdict, nothing to accept.
        findings_on_head = findings_on_head or (
            rv.has_threads
            and any(
                failed_to_post(s)
                or (
                    s.conclusion in ("neutral", "failure")
                    and not is_clean(s)
                    and not is_too_large(s)
                )
                for s in mine
            )
        )
        if any(s.conclusion == PENDING for s in mine):
            # A review still running on this commit decides; an earlier
            # result must not pass in the meantime.
            waiting.append(f"{rv.label} is still reviewing this commit.")
        elif is_clean(latest):
            passed.append(
                f"{rv.label} (a local /review-bugbot run of this diff)"
                if is_local_reuse(latest)
                else rv.label
            )
        else:
            raw = latest.conclusion or "unknown"
            # A success that failed to post is findings, not "ask for a fresh
            # review": a re-run of this commit does not clear a stated count.
            unposted_run = failed_to_post(latest)
            # Over the size limit is no findings and no "ask for a fresh
            # review": a re-run of the same diff hits the same limit.
            too_large_run = is_too_large(latest)
            too_large = too_large or too_large_run
            meaning = (
                "completed its review but failed to post findings"
                if unposted_run
                else (
                    "could not review this pull request: the change is over "
                    "its size limit"
                    if too_large_run
                    else _CONCLUSION_MEANING.get(raw, "did not give a clean pass")
                )
            )
            found_issues = found_issues or (
                (raw == "neutral" or unposted_run) and not too_large_run
            )
            # Bugbot reports findings as ``neutral``, or as ``failure`` where it
            # is set to fail on unresolved findings.
            only_findings = (
                only_findings
                and rv.has_threads
                and not too_large_run
                and (raw in ("neutral", "failure") or unposted_run)
            )
            failed.append(f"{rv.label} {meaning} (check concluded '{raw}').")
            failed_labels.append(rv.label)

    if failed:
        # ``failure`` is Bugbot's fail-on-unresolved findings verdict, so it
        # gets the findings guidance too, never "ask for a fresh review" (a
        # re-run on the same commit does not clear findings).
        if found_issues or only_findings:
            steps = [FIX_FINDINGS_STEP]
        elif too_large:
            steps = [TOO_LARGE_STEP]
        else:
            steps = [
                f"Ask for a fresh review: post `{BUGBOT_RERUN_COMMENT}` as a new "
                "top-level PR comment (not a reply), or push a new commit.",
            ]
        return Decision(
            outcome=FAILURE,
            title=(
                f"{failed_labels[0]} found issues"
                if found_issues and len(failed_labels) == 1
                else (
                    "Too large for AI review"
                    if too_large and not found_issues and len(failed_labels) == 1
                    else "AI review not clean"
                )
            ),
            summary=_summary(failed, passed, steps),
            findings_on_head=findings_on_head,
            findings_only=only_findings and not waiting,
        )
    if waiting:
        return Decision(
            outcome=PENDING,
            title="Waiting for AI review",
            summary=_summary(
                waiting,
                passed,
                [
                    "Nothing to do yet if the review is running. The gate turns "
                    "green when it finishes clean.",
                    f"No review showing up? Post `{BUGBOT_RERUN_COMMENT}` as a new "
                    "top-level PR comment. If that does nothing, Bugbot is probably "
                    "not enabled for this repository: ask a repository administrator.",
                ],
            ),
            findings_on_head=findings_on_head,
        )
    return Decision(
        outcome=SUCCESS,
        title="AI review passed",
        summary="Clean review from: " + ", ".join(passed) + ".",
        findings_on_head=findings_on_head,
    )


def _summary(problems: list[str], passed: list[str], steps: list[str]) -> str:
    lines = [*(f"- {p}" for p in problems)]
    if passed:
        lines += ["", "Already passed: " + ", ".join(passed) + "."]
    lines += ["", "**What to do:**", *(f"- {s}" for s in steps)]
    return "\n".join(lines)
