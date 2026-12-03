"""Carrying a clean Bugbot review over a rebase or a merge of the base."""

from __future__ import annotations

import pytest

from aigate import carry
from aigate.gate import Signal

HEAD = "h" * 40
OLD = "a" * 40
OLDER = "b" * 40
OPENED = "2026-12-03T08:00:00Z"
SKIPPED = (
    "**Final Result:** Bugbot skipped this commit because no file changed since "
    "the last review.\n"
)
CLEAN = "**Final Result:** Bugbot completed review - no issues found! ✅\n"
FOUND = "**Final Result:** Bugbot completed review and found 1 potential issue.\n"


def _run(conclusion, at, summary):
    return Signal(
        app_slug="cursor",
        name="Cursor Bugbot",
        conclusion=conclusion,
        started_at=at,
        completed_at=None if conclusion == "pending" else at,
        summary=summary,
    )


class Fake:
    """GitHub as ``carry.Reads`` sees it."""

    def __init__(self):
        self.runs = {OLD: [_run("success", "2026-12-03T09:00:00Z", CLEAN)]}
        self.heads = [OLD]
        self.pulls = {OLD: [frozenset({7})]}
        self.base_change = None
        self.pull_reviews = [("2026-12-03T09:05:00Z", True)]

    def reads(self):
        return carry.Reads(
            signals=lambda sha: self.runs.get(sha, []),
            previous_heads=lambda number, head: list(self.heads),
            run_pulls=lambda sha: self.pulls.get(sha, []),
            last_base_change=lambda number: self.base_change,
            pull_reviews=lambda number: list(self.pull_reviews),
        )


def _carry(fake, *, head_runs=None, required=("bugbot",)):
    return carry.carried_review(
        fake.reads(),
        number=7,
        head=HEAD,
        opened_at=OPENED,
        required=list(required),
        signals=(
            head_runs
            if head_runs is not None
            else [_run("neutral", "2026-12-03T10:00:00Z", SKIPPED)]
        ),
    )


def test_a_rebase_that_kept_the_change_carries_the_clean_review():
    got = _carry(Fake())
    assert got is not None and got.from_head == OLD
    assert got.signal.conclusion == "success" and got.signal.app_slug == "cursor"


def test_a_merge_of_the_base_that_kept_the_change_carries_too():
    # "Update branch": H merges the new base into X; same trees as a rebase.
    fake = Fake()
    fake.heads = [OLD]  # X is a parent of the merge, in the PR's commits
    assert _carry(fake) is not None


@pytest.mark.parametrize(
    "pulls",
    [
        [frozenset({7})],
        # A rebase moved X away: GitHub often lists no pull request then.
        [frozenset()],
        [frozenset(), frozenset({7})],
    ],
)
def test_runs_naming_this_pull_request_or_none_carry(pulls):
    fake = Fake()
    fake.pulls[OLD] = pulls
    assert _carry(fake) is not None


@pytest.mark.parametrize(
    "pulls",
    [[frozenset({9})], [frozenset({7, 9})], [frozenset({7}), frozenset({9})]],
)
def test_a_review_run_for_another_pull_request_is_not_carried(pulls):
    fake = Fake()
    fake.pulls[OLD] = pulls
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "old_runs",
    [
        [_run("neutral", "2026-12-03T09:00:00Z", FOUND)],
        # A finding, then a clean re-run: the finding is not accounted for.
        [
            _run("neutral", "2026-12-03T08:30:00Z", FOUND),
            _run("success", "2026-12-03T09:00:00Z", CLEAN),
        ],
        [
            _run("success", "2026-12-03T08:30:00Z", CLEAN),
            _run("neutral", "2026-12-03T09:00:00Z", FOUND),
        ],
        [_run("pending", "2026-12-03T09:00:00Z", None)],
        [_run("failure", "2026-12-03T09:00:00Z", "no result line")],
    ],
)
def test_only_a_spotless_review_history_is_carried(old_runs):
    fake = Fake()
    fake.runs[OLD] = old_runs
    assert _carry(fake) is None


def test_a_newer_red_review_is_never_skipped_for_an_older_clean_one():
    # Daybreak: X clean, a later head Y found something; H must not reach X.
    fake = Fake()
    fake.heads = [OLDER, OLD]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T09:30:00Z", FOUND)]
    assert _carry(fake) is None


def test_a_head_bugbot_only_skipped_is_passed_over_for_the_reviewed_one():
    fake = Fake()
    fake.heads = [OLDER, OLD]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T09:30:00Z", SKIPPED)]
    got = _carry(fake)
    assert got is not None and got.from_head == OLD


def test_a_review_from_before_the_pull_request_was_opened_is_not_carried():
    fake = Fake()
    fake.runs[OLD] = [_run("success", "2026-12-02T09:00:00Z", CLEAN)]
    assert _carry(fake) is None


def test_a_review_from_before_the_base_last_changed_is_not_carried():
    fake = Fake()
    fake.base_change = "2026-12-03T09:30:00Z"
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "head_runs",
    [
        [_run("success", "2026-12-03T10:00:00Z", CLEAN)],
        [
            _run("neutral", "2026-12-03T10:00:00Z", SKIPPED),
            _run("neutral", "2026-12-03T10:05:00Z", FOUND),
        ],
        [_run("pending", "2026-12-03T10:00:00Z", SKIPPED)],
        [],
    ],
)
def test_only_a_finished_skip_on_the_head_is_carried_to(head_runs):
    assert _carry(Fake(), head_runs=head_runs) is None


def test_only_bugbots_skip_is_answered():
    assert _carry(Fake(), required=("polyglot",)) is None


def test_no_earlier_head_is_no_carry():
    fake = Fake()
    fake.heads = []
    assert _carry(fake) is None


def test_too_many_unreviewed_heads_is_no_carry():
    fake = Fake()
    fake.heads = [f"{i:040x}" for i in range(carry.MAX_CANDIDATES)] + [OLD]
    assert _carry(fake) is None


def test_a_failed_read_raises_for_the_caller_to_fail_closed():
    fake = Fake()

    class BoomError(Exception):
        pass

    def boom(sha):
        raise BoomError()

    r = fake.reads()
    reads = carry.Reads(
        signals=r.signals,
        previous_heads=r.previous_heads,
        run_pulls=boom,
        last_base_change=r.last_base_change,
        pull_reviews=r.pull_reviews,
    )
    with pytest.raises(BoomError):
        carry.carried_review(
            reads,
            number=7,
            head=HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_run("neutral", "2026-12-03T10:00:00Z", SKIPPED)],
        )


def test_the_carried_signal_reads_as_a_clean_review():
    from aigate.gate import bugbot_result, decide

    got = _carry(Fake())
    assert bugbot_result(got.signal.summary).kind == "none"
    assert decide(["bugbot"], [got.signal]).outcome == "success"


def test_a_newer_red_head_listed_after_an_older_clean_one_still_decides():
    # Daybreak: clean A, force-push B (flagged), merge the base into B: A comes
    # first in the list, but B was reviewed last and its red decides.
    fake = Fake()
    fake.heads = [OLD, OLDER]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T09:30:00Z", FOUND)]
    assert _carry(fake) is None


def test_a_finding_fixed_by_a_newer_clean_head_carries_that_head():
    fake = Fake()
    fake.heads = [OLDER, OLD]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T08:30:00Z", FOUND)]
    got = _carry(fake)
    assert got is not None and got.from_head == OLD


def test_a_skip_from_before_the_base_last_changed_is_not_carried():
    # Daybreak: an old skip on H, a retarget, a clean review of X on the new
    # base, then H pushed back: H's skip compared against the old base.
    fake = Fake()
    fake.base_change = "2026-12-03T09:30:00Z"
    fake.runs[OLD] = [_run("success", "2026-12-03T09:45:00Z", CLEAN)]
    assert (
        _carry(fake, head_runs=[_run("neutral", "2026-12-03T09:20:00Z", SKIPPED)])
        is None
    )
    assert _carry(fake, head_runs=[_run("neutral", "2026-12-03T09:50:00Z", SKIPPED)])


def test_previous_heads_alternate_force_pushes_and_commits_newest_first():
    from aigate import github

    reply = {
        "data": {
            "repository": {
                "pullRequest": {
                    "timelineItems": {
                        "totalCount": 3,
                        "nodes": [
                            {"beforeCommit": {"oid": f}} for f in ("F1", "F2", "F3")
                        ],
                    },
                    "commits": {
                        "totalCount": 3,
                        "nodes": [{"commit": {"oid": c}} for c in ("C1", "C2", "H")],
                    },
                }
            }
        }
    }
    assert github.previous_heads_from(reply, "h") == ["f3", "c2", "f2", "c1", "f1"]


def test_unreviewed_heads_filling_the_window_ahead_of_a_red_one_is_no_carry():
    # Opus: clean X, force-push R (flagged), then many empty commits: the red
    # R must be read, or nothing is carried.
    fake = Fake()
    filler = [f"{i:040x}" for i in range(carry.MAX_CANDIDATES)]
    fake.heads = [OLD, *filler, OLDER]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T09:30:00Z", FOUND)]
    assert _carry(fake) is None


def test_a_re_run_of_an_old_clean_head_does_not_jump_a_newer_red_one():
    # Opus: X clean, R red after it, X re-run later: X is "newest" by time,
    # but R's red started after X was first reviewed.
    fake = Fake()
    fake.heads = [OLDER, OLD]
    fake.runs[OLD] = [
        _run("success", "2026-12-03T09:00:00Z", CLEAN),
        _run("success", "2026-12-03T09:40:00Z", CLEAN),
    ]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T09:30:00Z", FOUND)]
    assert _carry(fake) is None


@pytest.mark.parametrize("key", ["timelineItems", "commits"])
@pytest.mark.parametrize("total", [51, None])
def test_an_incomplete_list_of_earlier_heads_raises(key, total):
    from aigate import github

    pull = {
        "timelineItems": {"totalCount": 0, "nodes": []},
        "commits": {"totalCount": 1, "nodes": [{"commit": {"oid": "C1"}}]},
    }
    pull[key]["totalCount"] = total
    reply = {"data": {"repository": {"pullRequest": pull}}}
    with pytest.raises(github.GitHubError):
        github.previous_heads_from(reply, "h")


@pytest.mark.parametrize("clean", [False])
def test_a_red_review_on_a_squashed_away_commit_is_no_carry(clean):
    # Daybreak: clean A, red R, then squash R away: R is in no list of heads,
    # but Bugbot's review of it stays on the pull request.
    fake = Fake()
    fake.pull_reviews.append(("2026-12-03T09:30:00Z", clean))
    assert _carry(fake) is None


def test_a_red_review_before_the_carried_one_does_not_block():
    # A finding fixed by the head that is carried: its review came first.
    fake = Fake()
    fake.pull_reviews.insert(0, ("2026-12-03T08:40:00Z", False))
    assert _carry(fake) is not None


def test_a_review_after_the_heads_skip_is_not_what_the_skip_compared():
    # Daybreak: red R, H skipped against it, then a fixed X reviewed clean and
    # H force-pushed back: H's old skip must not carry X's review.
    fake = Fake()
    fake.heads = [OLD, OLDER]
    fake.runs[OLDER] = [_run("neutral", "2026-12-03T08:30:00Z", FOUND)]
    fake.runs[OLD] = [_run("success", "2026-12-03T10:30:00Z", CLEAN)]
    fake.pull_reviews = [
        ("2026-12-03T08:35:00Z", False),
        ("2026-12-03T10:35:00Z", True),
    ]
    assert _carry(fake) is None


def _review(body, at="2026-12-03T09:00:00Z", login="cursor[bot]"):
    return {"user": {"login": login}, "body": body, "submitted_at": at}


def test_bugbot_reviews_read_clean_findings_and_stale():
    from aigate import github
    from aigate.reviewers import REVIEWERS

    mark = github.BUGBOT_REVIEW_MARK
    pages = [
        [
            _review(
                f"{mark}\n✅ Bugbot reviewed your changes and found no new issues!"
            ),
            _review(
                f"{mark}\nCursor Bugbot has reviewed your changes and found 1 potential issue."
            ),
            _review(
                f"{mark}\n<!-- BUGBOT_REVIEW_STALE -->\nStale Bugbot comment from a previous run."
            ),
            _review("", login="cursor[bot]"),
            _review(f"{mark}\nforged", login="someone"),
        ]
    ]
    got = github.bugbot_reviews_from(pages, REVIEWERS["bugbot"])
    assert [clean for _, clean in got] == [True, False, False]


@pytest.mark.parametrize("pages", [None, {"x": 1}, [{"x": 1}], [["nope"]]])
def test_malformed_review_pages_raise(pages):
    from aigate import github
    from aigate.reviewers import REVIEWERS

    with pytest.raises(github.GitHubError):
        github.bugbot_reviews_from(pages, REVIEWERS["bugbot"])
