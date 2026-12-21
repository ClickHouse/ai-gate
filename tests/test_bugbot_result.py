"""Reading what a Cursor Bugbot run did from its last result line."""

from __future__ import annotations

import pytest

from aigate.gate import BugbotResult, bugbot_result

# Live summaries (output.summary of Cursor Bugbot check runs), trimmed to the
# progress lines and the result line.
LIVE = {
    "found one": (
        "Bugbot Analysis Progress (8m 5s elapsed)\n\n"
        "✅ Gathered PR context (3s)\n✅ Completed bug detection (7m 59s)\n"
        "✅ Posted analysis results (4s)\n\n"
        "**Final Result:** Bugbot completed review and found 1 potential issue.\n\n"
        "Request ID: redacted\n",
        BugbotResult("found", 1),
    ),
    "found two": (
        "**Final Result:** Bugbot completed review and found 2 potential issues.\n",
        BugbotResult("found", 2),
    ),
    "found one, three carried": (
        "**Final Result:** Bugbot completed review and found 1 potential issue. "
        "3 previously reported issues remain unresolved.\n",
        BugbotResult("found", 1),
    ),
    "none new, one carried": (
        "**Final Result:** Bugbot completed review - no issues found. "
        "1 previously reported issue remain unresolved.\n",
        BugbotResult("none"),
    ),
    "no new, one carried": (
        "Bugbot Analysis Progress (3m 15s elapsed)\n\n"
        "✅ Gathered PR context (4s)\n✅ Completed bug detection (3m 6s)\n"
        "✅ Posted analysis results (4s)\n\n"
        "**Final Result:** Bugbot completed review - no new issues found. "
        "1 previously reported issue remain unresolved.\n\n"
        "Request ID: redacted\n",
        BugbotResult("none"),
    ),
    "cancelled, base changed": (
        "Bugbot Analysis Progress (6m 51s elapsed)\n\n"
        "✅ Gathered PR context (16s)\n✅ ❌ Run was cancelled (1s)\n\n"
        "**Result:** Bugbot run cancelled because the base branch changed and the "
        "reviewed diff is no longer current\n\n"
        "Request ID: redacted\n",
        BugbotResult("cancelled"),
    ),
    # LIVE 2026-12-01: a push 15 s into the review.
    "cancelled, new commit pushed": (
        "**Result:** Bugbot run cancelled because a new commit was pushed to the PR",
        BugbotResult("cancelled"),
    ),
    "cancelled, request cancelled": (
        "**Result:** Bugbot run cancelled because the review request was cancelled\n",
        BugbotResult("cancelled"),
    ),
    # LIVE 2026-12-03 (a `bugbot run` review of a rebased head).
    "none, exclaimed": (
        "Bugbot Analysis Progress (3m 20s elapsed)\n\n"
        "✅ Gathered PR context (9s)\n✅ Completed bug detection (3m 9s)\n"
        "✅ Posted analysis results (2s)\n\n"
        "**Final Result:** Bugbot completed review - no issues found! ✅\n\n"
        "Request ID: redacted\n",
        BugbotResult("none"),
    ),
    # LIVE 2026-12-03: a rebase onto newer main (or a merge of main) left the
    # pull request's change as it was.
    "skipped, nothing changed": (
        "Bugbot Analysis Progress (8s elapsed)\n\n"
        "✅ Gathered PR context (8s)\n"
        "✅ No file changed since the last review (0s)\n\n"
        "**Final Result:** Bugbot skipped this commit because no file changed "
        "since the last review.\n\n"
        "Request ID: redacted\n",
        BugbotResult("skipped"),
    ),
    # LIVE 2026-12-18: langfuse/infrastructure#1906. The review finished
    # (neutral) and the inline comment was never created.
    "unposted one": (
        "Bugbot Analysis Progress (2m 27s elapsed)\n\n"
        "✅ Gathered PR context (4s)\n✅ Completed bug detection (2m 20s)\n"
        "✅ Posted analysis results (3s)\n\n"
        "**Final Result:** Bugbot completed review but failed to post 1 issue.\n\n"
        "Request ID: redacted\n",
        BugbotResult("unposted", 1),
    ),
    # LIVE 2026-12-21: a 37k-line upstream sync, neutral. The marker is the
    # whole result line; the reason is on the next line.
    "too large": (
        "Bugbot Analysis Progress (16s elapsed)\n\n"
        "✅ Diff is too large to review (16s)\n\n"
        "**Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW -->\n"
        "This PR is too large for Bugbot to review. It changes 37,452 lines and "
        "3,894,043 characters. Split the change into smaller pull requests to get "
        "a review.\n\n"
        "Request ID: redacted\n",
        BugbotResult("too_large"),
    ),
}


@pytest.mark.parametrize("name", list(LIVE))
def test_the_live_summaries_are_read(name):
    summary, expected = LIVE[name]
    assert bugbot_result(summary) == expected


@pytest.mark.parametrize(
    "summary",
    [
        # A result line split over two lines does not parse as one.
        "**Final Result:** Bugbot completed review -\nno issues found.\n",
        "**Final Result:**\nBugbot completed review - no issues found.\n",
        "**Result:** Bugbot run cancelled because the base branch changed and\n"
        "the reviewed diff is no longer current\n",
        # Clean wording with more on the same line is not the clean line.
        "**Final Result:** Bugbot failed; no issues found.\n",
        "**Final Result:** Bugbot completed review - no issues found. Bugbot "
        "failed to post 2 issues.\n",
        "**Result:** Bugbot run cancelled because the review request was "
        "cancelled; found 0 potential issues\n",
        # The wording without its result label, or under the other label.
        "Bugbot completed review - no issues found.\n",
        "**Result:** Bugbot completed review - no issues found.\n",
        "**Final Result:** Bugbot run cancelled because the review request was "
        "cancelled\n",
        "**Result:** Bugbot skipped this commit because no file changed since "
        "the last review.\n",
        # The skip wording with more on the line is not a skip.
        "**Final Result:** Bugbot skipped this commit because no file changed "
        "since the last review. Found 1 potential issue.\n",
        "**Final Result:** Bugbot completed review - no issues found! ✅ Bugbot "
        "failed to post 2 issues.\n",
        # A count of 0 is not the live sentence, and neither is a carried tail
        # or the cancel label. Those stay unknown.
        "**Final Result:** Bugbot completed review but failed to post 0 issues.\n",
        "**Final Result:** Bugbot completed review but failed to post 1 issue. "
        "1 previously reported issue remain unresolved.\n",
        "**Result:** Bugbot completed review but failed to post 1 issue.\n",
        # The size-limit marker under the other label, or with more on its line.
        "**Final Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW -->\n",
        "**Result:** <!-- BUGBOT_TOO_LARGE_TO_REVIEW --> found 1 potential issue\n",
        # Nothing at all.
        "",
        None,
    ],
)
def test_anything_else_is_not_understood(summary):
    assert bugbot_result(summary).kind == "unknown"


def test_failed_to_post_reads_the_plural_count():
    summary = "**Final Result:** Bugbot completed review but failed to post 2 issues.\n"
    assert bugbot_result(summary) == BugbotResult("unposted", 2)


def test_only_the_last_result_line_counts():
    # An earlier line cannot stand for the run's result, either way.
    undercount = (
        "**Final Result:** Bugbot completed review and found 0 potential issues.\n"
        "**Final Result:** Bugbot completed review and found 2 potential issues.\n"
    )
    assert bugbot_result(undercount) == BugbotResult("found", 2)
    clean_then_error = (
        "**Final Result:** Bugbot completed review - no issues found.\n"
        "**Final Result:** Bugbot failed to complete the review.\n"
    )
    assert bugbot_result(clean_then_error).kind == "unknown"
    cancel_then_review = (
        "**Result:** Bugbot run cancelled because the review request was cancelled\n"
        "**Final Result:** Bugbot completed review and found 1 potential issue.\n"
    )
    assert bugbot_result(cancel_then_review) == BugbotResult("found", 1)


def test_a_result_mentioned_mid_line_is_not_a_result_line():
    summary = (
        "note: **Final Result:** Bugbot completed review - no issues found.\n"
        "**Final Result:** Bugbot completed review and found 1 potential issue.\n"
    )
    assert bugbot_result(summary) == BugbotResult("found", 1)
