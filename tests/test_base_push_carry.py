"""Carrying a clean Bugbot review over a force-push of the base (a stack rebase).

The gate proves the pull request's own diff did not change: the base's tip
when the review ran (from the branch's activity log) against the reviewed
head, patch for patch against the base now and the head now, and every file
in it the same blob and mode on both sides.
"""

from __future__ import annotations

import dataclasses

import pytest

from aigate import carry, cli, github
from aigate.gate import SUCCESS, Signal

HEAD = "c" * 40
X = "a" * 40
OLDER = "b" * 40
B_REV = "1" * 40  # the parent's tip when Bugbot reviewed X
B_MID = "2" * 40  # an ordinary push to the parent after the review
B_NEW = "3" * 40  # the parent after the stack was rebased
MB_OLD = "4" * 40  # the merge base of the reviewed diff
MB_NOW = "5" * 40  # the merge base of the diff now
BLOB_BASE = "6" * 40
BLOB_HEAD = "7" * 40
REGULAR, EXECUTABLE = 0o100644, 0o100755
X_PUSHED = "2026-12-15T13:42:40Z"
PARENT = "feat/parent"
CHILD = "feat/child"
OPENED = "2026-12-15T13:40:00Z"
CREATED = "2026-12-15T13:30:00Z"
REVIEW_START = "2026-12-15T13:43:03Z"
REVIEW_END = "2026-12-15T13:46:06Z"
FORCED = "2026-12-15T14:05:11Z"
SKIP_AT = "2026-12-15T14:05:20Z"

SKIPPED = (
    "**Final Result:** Bugbot skipped this commit because no file changed since "
    "the last review.\n"
)
CLEAN = "**Final Result:** Bugbot completed review - no issues found! ✅\n"
FOUND = "**Final Result:** Bugbot completed review and found 1 potential issue.\n"

# The pull request's diff as GitHub's compare lists it; a rebase moves its
# hunks (the line numbers), nothing else.
REVIEWED_FILES = [
    {
        "filename": "src/a.py",
        "status": "modified",
        "sha": "e" * 40,
        "patch": "@@ -10,3 +10,4 @@ def f():\n a\n+b\n c",
    }
]
REBASED_FILES = [
    {
        "filename": "src/a.py",
        "status": "modified",
        "sha": "f" * 40,
        "patch": "@@ -40,3 +44,4 @@ def f():\n a\n+b\n c",
    }
]


def _run(conclusion, started, summary, completed=None):
    return Signal(
        app_slug="cursor",
        name="Cursor Bugbot",
        conclusion=conclusion,
        started_at=started,
        completed_at=completed or started,
        summary=summary,
    )


def _activity(at, kind, before, after):
    return carry.BranchActivity(at, kind, before, after)


class Fake:
    """GitHub as ``carry.BasePushReads`` sees it, for a two-branch stack."""

    def __init__(self):
        self.runs = {X: [_run("success", REVIEW_START, CLEAN, REVIEW_END)]}
        self.heads = [X]
        self.pulls = {X: [frozenset({7})]}
        self.pull_reviews: list[tuple[str, bool]] = []
        self.changes = [carry.BaseChange(FORCED, "base_ref_force_pushed")]
        self.activity = [
            _activity(FORCED, "force_push", B_REV, B_NEW),
            _activity(CREATED, "branch_creation", "0" * 40, B_REV),
        ]
        # The head branch's own log: X pushed as its tip before the review.
        self.head_activity = [_activity(X_PUSHED, "force_push", OLDER, X)]
        self.compares = {(B_REV, X): REVIEWED_FILES, (PARENT, HEAD): REBASED_FILES}
        self.merge_bases: dict[tuple[str, str], str] = {}
        # Each side of the diff is the same file, byte for byte.
        self.trees = {
            X: {"src/a.py": (BLOB_HEAD, REGULAR)},
            HEAD: {"src/a.py": (BLOB_HEAD, REGULAR)},
            MB_OLD: {"src/a.py": (BLOB_BASE, REGULAR)},
            MB_NOW: {"src/a.py": (BLOB_BASE, REGULAR)},
        }
        self.compared: list[tuple[str, str]] = []

    def compare(self, base, head):
        self.compared.append((base, head))
        files = self.compares.get((base, head))
        if files is None:
            return None
        default = MB_OLD if head == X else MB_NOW
        return carry.Comparison(files, self.merge_bases.get((base, head), default))

    def tree_entries(self, sha, paths):
        return {p: self.trees[sha][p] for p in paths}  # KeyError: a missing one

    def reads(self):
        return carry.BasePushReads(
            carry=carry.Reads(
                signals=lambda sha: self.runs.get(sha, []),
                previous_heads=lambda number, head: list(self.heads),
                run_pulls=lambda sha: self.pulls.get(sha, []),
                last_base_change=lambda number: (
                    self.changes[-1].created_at if self.changes else None
                ),
                pull_reviews=lambda number: list(self.pull_reviews),
            ),
            base_changes=lambda number: list(self.changes),
            branch_activity=lambda ref: list(
                self.activity if ref == PARENT else self.head_activity
            ),
            compare=self.compare,
            tree_entries=self.tree_entries,
        )


def _carry(fake, *, head_runs=None, required=("bugbot",), base_ref=PARENT):
    return carry.base_push_carried_review(
        fake.reads(),
        number=7,
        head=HEAD,
        opened_at=OPENED,
        required=list(required),
        signals=(
            head_runs if head_runs is not None else [_run("neutral", SKIP_AT, SKIPPED)]
        ),
        base_ref=base_ref,
        head_ref=CHILD,
    )


def test_a_stack_rebase_that_kept_the_diff_carries_the_clean_review():
    fake = Fake()
    got = _carry(fake)
    assert got is not None and got.from_head == X and got.over_base_push
    assert got.signal.conclusion == SUCCESS and got.signal.app_slug == "cursor"
    # The proof read the diff Bugbot reviewed and the diff that lands now.
    assert fake.compared == [(PARENT, HEAD), (B_REV, X)]


def test_the_carried_review_counts_from_the_base_change_and_the_skip():
    got = _carry(Fake())
    assert got is not None
    # Every reader that counts runs from the base's last change counts it.
    assert got.signal.started_at == SKIP_AT >= FORCED


def test_a_child_pushed_just_before_its_parent_still_carries():
    # A stack push can land the child's head a second before the parent:
    # the skip then predates the base change, and the carry counts from it.
    fake = Fake()
    got = _carry(fake, head_runs=[_run("neutral", "2026-12-15T14:05:09Z", SKIPPED)])
    assert got is not None and got.signal.started_at == FORCED


def test_a_parent_that_dropped_a_commit_the_child_has_is_no_carry():
    # The parent no longer has the commit, so it is in the child's diff now:
    # code no review saw. The diff grew; the patches differ.
    fake = Fake()
    fake.compares[(PARENT, HEAD)] = [
        *REBASED_FILES,
        {
            "filename": "src/b.py",
            "status": "added",
            "sha": "9" * 40,
            "patch": "@@ -0,0 +1 @@\n+unreviewed()",
        },
    ]
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "patch",
    [
        "@@ -40,3 +44,4 @@ def f():\n a\n+B\n c",  # a changed line
        "@@ -40,3 +44,5 @@ def f():\n a\n+b\n+c2\n c",  # a line added
        "@@ -40,3 +44,4 @@ def f():\n z\n+b\n c",  # context only: still strict
    ],
)
def test_any_other_change_to_the_patch_is_no_carry(patch):
    fake = Fake()
    fake.compares[(PARENT, HEAD)] = [{**REBASED_FILES[0], "patch": patch}]
    assert _carry(fake) is None


def test_the_review_is_compared_on_the_tip_it_read_not_the_force_pushs_before():
    # An ordinary push to the parent after the review leaves no event on the
    # child. Its tip, B_MID, is the force-push's "before"; comparing X there
    # would hide that the review saw a different diff. The activity log names
    # B_REV, and the diff Bugbot reviewed on it does not match.
    fake = Fake()
    fake.activity = [
        _activity(FORCED, "force_push", B_MID, B_NEW),
        _activity("2026-12-15T13:50:00Z", "push", B_REV, B_MID),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    fake.compares[(B_MID, X)] = REBASED_FILES  # what a wrong tip would show
    fake.compares[(B_REV, X)] = [
        {**REVIEWED_FILES[0], "patch": "@@ -10,3 +10,3 @@ def f():\n a\n c"}
    ]
    assert _carry(fake) is None
    assert (B_MID, X) not in fake.compared


@pytest.mark.parametrize(
    "event",
    [
        "base_ref_changed",
        "automatic_base_change_succeeded",
        "automatic_base_change_failed",
    ],
)
def test_a_retarget_since_the_review_is_no_carry(event):
    fake = Fake()
    fake.changes = [
        carry.BaseChange("2026-12-15T14:00:00Z", event),
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
    ]
    assert _carry(fake) is None


def test_a_retarget_before_the_review_does_not_block():
    fake = Fake()
    fake.changes = [
        carry.BaseChange("2026-12-15T13:41:00Z", "base_ref_changed"),
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
    ]
    assert _carry(fake) is not None


def test_a_base_change_while_the_review_ran_is_no_carry():
    fake = Fake()
    fake.changes = [
        carry.BaseChange("2026-12-15T13:45:00Z", "base_ref_force_pushed"),
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
    ]
    assert _carry(fake) is None


def test_no_base_change_since_the_review_is_the_ordinary_carrys_case():
    fake = Fake()
    fake.changes = [carry.BaseChange("2026-12-15T13:41:00Z", "base_ref_force_pushed")]
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "at",
    [
        "2026-12-15T13:42:30Z",  # within the margin before the review
        "2026-12-15T13:44:00Z",  # while it ran
    ],
)
def test_a_push_close_to_the_review_counts_both_tips_it_may_have_read(at):
    # Which tip the review read is open: each must give the same diff.
    fake = Fake()
    fake.head_activity = [_activity("2026-12-15T13:40:30Z", "push", OLDER, X)]
    fake.activity = [
        _activity(FORCED, "force_push", B_MID, B_NEW),
        _activity(at, "push", B_REV, B_MID),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    fake.compares[(B_MID, X)] = REVIEWED_FILES
    assert _carry(fake) is not None
    assert {(B_REV, X), (B_MID, X)} <= set(fake.compared)
    fake.compares[(B_MID, X)] = [
        {**REVIEWED_FILES[0], "patch": "@@ -10,3 +10,3 @@ def f():\n a\n c"}
    ]
    assert _carry(fake) is None


OLD_TIP_FILES = [{**REVIEWED_FILES[0], "patch": "@@ -10,3 +10,3 @@ def f():\n a\n c"}]


def _close_push(fake, *, x_pushed):
    """The parent force-pushed 13 s before the review of X started."""
    fake.activity = [
        _activity(FORCED, "force_push", B_MID, B_NEW),
        _activity("2026-12-15T13:42:50Z", "force_push", B_REV, B_MID),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    fake.compares[(B_MID, X)] = REVIEWED_FILES
    fake.compares[(B_REV, X)] = OLD_TIP_FILES
    fake.head_activity = [_activity(x_pushed, "force_push", OLDER, X)]


def test_a_review_of_a_head_pushed_after_its_base_read_the_new_base():
    # The stack's rebase: parent, then child, then Bugbot on the child. X did
    # not exist before the parent's push, so neither did a review of it.
    fake = Fake()
    _close_push(fake, x_pushed="2026-12-15T13:42:55Z")
    assert _carry(fake) is not None
    assert (B_REV, X) not in fake.compared


@pytest.mark.parametrize(
    "x_pushed",
    [
        "2026-12-15T13:42:40Z",  # pushed before the parent: either tip
        "2026-12-15T13:42:50Z",  # the same second: either tip
    ],
)
def test_a_head_pushed_before_its_base_counts_both_tips(x_pushed):
    fake = Fake()
    _close_push(fake, x_pushed=x_pushed)
    assert _carry(fake) is None
    assert (B_REV, X) in fake.compared


def test_a_head_never_pushed_to_this_pull_requests_branch_is_no_carry():
    # A commit merged in from elsewhere was reviewed on another pull request.
    fake = Fake()
    fake.head_activity = [_activity(FORCED, "force_push", X, HEAD)]  # not X's
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "pulls",
    [
        [frozenset()],  # closing a pull request empties the association
        [frozenset({7}), frozenset()],
        [frozenset({9})],
        [],
    ],
)
def test_a_review_that_does_not_name_this_pull_request_is_no_carry(pulls):
    fake = Fake()
    fake.pulls[X] = pulls
    assert _carry(fake) is None


def test_a_patch_that_moved_within_its_file_is_no_carry():
    # The same patch text can apply in another place of the same file (two
    # blocks with the same lines around them): the base side of the file
    # differs, and with it what the change does.
    fake = Fake()
    fake.trees[MB_NOW] = {"src/a.py": ("8" * 40, REGULAR)}
    assert _carry(fake) is None


@pytest.mark.parametrize("side", [X, HEAD, MB_OLD, MB_NOW])
def test_a_mode_change_on_either_side_is_no_carry(side):
    # A compare entry has no mode: a script made executable under a reviewed
    # text edit shows only the text.
    fake = Fake()
    blob = fake.trees[side]["src/a.py"][0]
    fake.trees[side] = {"src/a.py": (blob, EXECUTABLE)}
    assert _carry(fake) is None


def test_a_different_file_on_the_head_side_is_no_carry():
    fake = Fake()
    fake.trees[HEAD] = {"src/a.py": ("9" * 40, REGULAR)}
    assert _carry(fake) is None


def test_an_added_file_is_proven_on_its_head_side_only():
    added = {
        "filename": "src/new.py",
        "status": "added",
        "sha": BLOB_HEAD,
        "patch": "@@ -0,0 +1 @@\n+x",
    }
    fake = Fake()
    fake.compares[(B_REV, X)] = [*REVIEWED_FILES, added]
    fake.compares[(PARENT, HEAD)] = [*REBASED_FILES, added]
    for sha in (X, HEAD):
        fake.trees[sha]["src/new.py"] = (BLOB_HEAD, REGULAR)
    assert _carry(fake) is not None


def test_a_diff_larger_than_the_proven_limit_is_no_carry():
    files = [
        {"filename": f"f{i}.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+x"}
        for i in range(carry.MAX_PROVEN_FILES + 1)
    ]
    fake = Fake()
    fake.compares[(B_REV, X)] = files
    fake.compares[(PARENT, HEAD)] = files
    assert _carry(fake) is None


def test_a_base_with_no_logged_history_before_the_review_is_no_carry():
    # The branch's first logged entry is a push inside the window: the tip it
    # moved from is the one the review may have read, and is not known to be
    # the only one.
    fake = Fake()
    fake.head_activity = [_activity("2026-12-15T13:40:30Z", "push", OLDER, X)]
    fake.activity = [
        _activity(FORCED, "force_push", B_MID, B_NEW),
        _activity("2026-12-15T13:44:00Z", "push", B_REV, B_MID),
    ]
    fake.compares[(B_MID, X)] = REVIEWED_FILES
    assert _carry(fake) is None


def test_a_retarget_after_the_head_was_pushed_is_no_carry():
    # Between X's push and the review's start: which base it read is open.
    fake = Fake()
    fake.head_activity = [_activity("2026-12-15T13:30:30Z", "push", OLDER, X)]
    fake.changes = [
        carry.BaseChange("2026-12-15T13:35:00Z", "base_ref_changed"),
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
    ]
    assert _carry(fake) is None


def test_a_head_pushed_long_before_its_review_counts_every_tip_since():
    # A ``bugbot run`` long after the push: the review may have read any tip
    # since X existed (nothing bounds Bugbot's start to its read), so the
    # tip before the later base push counts too.
    fake = Fake()
    fake.head_activity = [_activity("2026-12-15T13:34:00Z", "push", OLDER, X)]
    fake.activity = [
        _activity(FORCED, "force_push", B_MID, B_NEW),
        _activity("2026-12-15T13:35:00Z", "push", B_REV, B_MID),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    fake.compares[(B_MID, X)] = REVIEWED_FILES
    fake.compares[(B_REV, X)] = OLD_TIP_FILES
    assert _carry(fake) is None
    assert (B_REV, X) in fake.compared
    fake.compares[(B_REV, X)] = REVIEWED_FILES
    assert _carry(fake) is not None


def test_a_head_that_arrived_after_its_review_began_is_no_carry():
    # Reviewed elsewhere, then pushed here: the review is not this one's.
    fake = Fake()
    fake.head_activity = [_activity("2026-12-15T13:59:00Z", "force_push", OLDER, X)]
    assert _carry(fake) is None


def test_a_full_page_of_head_branch_activity_is_no_carry():
    # X's first push may be older than the page: the window is unknown.
    fake = Fake()
    fake.head_activity = [
        _activity(X_PUSHED, "force_push", OLDER, X),
        *(
            _activity(f"2026-12-15T15:{i // 60:02d}:{i % 60:02d}Z", "push", X, X)
            for i in range(carry.BRANCH_ACTIVITY_PAGE - 1)
        ),
    ]
    assert _carry(fake) is None


def test_a_review_just_after_its_base_was_created_carries():
    # A stack opened at once: the parent branch is created seconds before
    # the child's review starts, and there is no tip before it.
    fake = Fake()
    fake.activity = [
        _activity(FORCED, "force_push", B_REV, B_NEW),
        _activity("2026-12-15T13:42:49Z", "branch_creation", "0" * 40, B_REV),
    ]
    assert _carry(fake) is not None


def test_a_deletion_of_the_base_close_to_the_review_is_no_carry():
    fake = Fake()
    fake.activity = [
        _activity(FORCED, "force_push", B_REV, B_NEW),
        _activity("2026-12-15T13:44:00Z", "branch_deletion", B_REV, "0" * 40),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    assert _carry(fake) is None


def test_more_tips_than_the_limit_is_no_carry():
    fake = Fake()
    fake.activity = [
        _activity(FORCED, "force_push", B_REV, B_NEW),
        *(
            _activity(f"2026-12-15T13:44:{i:02d}Z", "push", B_REV, f"{i:x}" * 40)
            for i in range(4, carry.MAX_BASE_TIPS + 4)
        ),
        _activity(CREATED, "branch_creation", "0" * 40, B_REV),
    ]
    for i in range(4, carry.MAX_BASE_TIPS + 4):
        fake.compares[(f"{i:x}" * 40, X)] = REVIEWED_FILES
    assert _carry(fake) is None


def test_a_full_page_of_activity_after_the_review_is_no_carry():
    fake = Fake()
    fake.activity = [
        _activity(f"2026-12-15T15:{i // 60:02d}:{i % 60:02d}Z", "push", B_REV, B_NEW)
        for i in range(carry.BRANCH_ACTIVITY_PAGE)
    ]
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "tip",
    [
        _activity(CREATED, "branch_deletion", B_REV, "0" * 40),
        _activity(CREATED, "push", B_REV, "0" * 40),
        _activity(CREATED, "push", B_REV, "not-a-sha"),
        _activity("yesterday", "push", B_REV, B_REV),
    ],
)
def test_a_tip_that_cannot_be_read_is_no_carry(tip):
    fake = Fake()
    fake.activity = [_activity(FORCED, "force_push", B_REV, B_NEW), tip]
    assert _carry(fake) is None


def test_a_base_that_did_not_exist_at_the_review_is_no_carry():
    fake = Fake()
    fake.activity = [_activity(FORCED, "force_push", B_REV, B_NEW)]
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "x_runs",
    [
        [_run("neutral", REVIEW_START, FOUND, REVIEW_END)],
        [_run("pending", REVIEW_START, "", None)],
        # Reviewed before the pull request was opened: another pull request's.
        [_run("success", "2026-12-15T13:35:00Z", CLEAN, "2026-12-15T13:38:00Z")],
    ],
)
def test_only_a_spotless_review_of_this_pull_request_is_carried(x_runs):
    fake = Fake()
    if x_runs[0].conclusion == "pending":
        x_runs = [dataclasses.replace(x_runs[0], completed_at=None)]
    fake.runs[X] = x_runs
    assert _carry(fake) is None


def test_a_newer_red_review_on_another_head_is_no_carry():
    fake = Fake()
    fake.heads = [X, OLDER]
    fake.runs[OLDER] = [_run("neutral", "2026-12-15T13:50:00Z", FOUND)]
    assert _carry(fake) is None


def test_a_red_review_on_the_pull_request_since_is_no_carry():
    fake = Fake()
    fake.pull_reviews = [("2026-12-15T13:47:00Z", False)]
    assert _carry(fake) is None


def test_a_review_run_for_another_pull_request_is_no_carry():
    fake = Fake()
    fake.pulls[X] = [frozenset({9})]
    assert _carry(fake) is None


@pytest.mark.parametrize(
    "head_runs",
    [
        [],
        [_run("pending", SKIP_AT, "", None)],
        [_run("neutral", SKIP_AT, SKIPPED), _run("success", SKIP_AT, CLEAN)],
        # A skip from before the pull request was opened.
        [_run("neutral", "2026-12-15T13:39:00Z", SKIPPED)],
    ],
)
def test_only_finished_skips_of_this_pull_request_are_carried_to(head_runs):
    head_runs = [
        dataclasses.replace(r, completed_at=None) if r.conclusion == "pending" else r
        for r in head_runs
    ]
    assert _carry(Fake(), head_runs=head_runs) is None


def test_a_gate_without_bugbot_or_without_a_base_carries_nothing():
    assert _carry(Fake(), required=("other",)) is None
    assert _carry(Fake(), base_ref=None) is None


@pytest.mark.parametrize("missing", [(B_REV, X), (PARENT, HEAD)])
def test_a_comparison_github_does_not_have_is_no_carry(missing):
    fake = Fake()
    del fake.compares[missing]
    assert _carry(fake) is None


def test_a_failed_read_raises_for_the_caller_to_fail_closed():
    fake = Fake()
    reads = fake.reads()

    def boom(ref):
        raise github.GitHubError("HTTP 403")

    reads = carry.BasePushReads(
        carry=reads.carry,
        base_changes=reads.base_changes,
        branch_activity=boom,
        compare=reads.compare,
        tree_entries=reads.tree_entries,
    )
    with pytest.raises(github.GitHubError):
        carry.base_push_carried_review(
            reads,
            number=7,
            head=HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_run("neutral", SKIP_AT, SKIPPED)],
            base_ref=PARENT,
            head_ref=CHILD,
        )


def test_a_last_base_change_that_is_no_force_push_reads_no_history():
    fake = Fake()
    fake.changes = [
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
        carry.BaseChange("2026-12-15T14:06:00Z", "base_ref_changed"),
    ]
    read = []
    reads = fake.reads()
    reads = carry.BasePushReads(
        carry=carry.Reads(
            signals=reads.carry.signals,
            previous_heads=lambda n, h: read.append(1) or [X],
            run_pulls=reads.carry.run_pulls,
            last_base_change=reads.carry.last_base_change,
            pull_reviews=reads.carry.pull_reviews,
        ),
        base_changes=reads.base_changes,
        branch_activity=reads.branch_activity,
        compare=reads.compare,
        tree_entries=reads.tree_entries,
    )
    got = carry.base_push_carried_review(
        reads,
        number=7,
        head=HEAD,
        opened_at=OPENED,
        required=["bugbot"],
        signals=[_run("neutral", SKIP_AT, SKIPPED)],
        base_ref=PARENT,
        head_ref=CHILD,
    )
    assert got is None and read == []


def test_remembered_reads_ask_github_once_each():
    calls = []

    def signals(sha):
        calls.append(sha)
        return [_run("success", REVIEW_START, CLEAN, REVIEW_END)]

    reads = carry.remembered(
        carry.Reads(
            signals=signals,
            previous_heads=lambda n, h: [X],
            run_pulls=lambda sha: [],
            last_base_change=lambda n: None,
            pull_reviews=lambda n: [],
        )
    )
    assert reads.signals(X) == reads.signals(X)
    reads.signals(OLDER)
    assert calls == [X, OLDER]


def test_the_gate_reads_the_history_once_for_both_carries(mocker):
    fake = Fake()
    calls = []
    base = fake.reads()
    counting = carry.Reads(
        signals=lambda sha: calls.append(sha) or base.carry.signals(sha),
        previous_heads=base.carry.previous_heads,
        run_pulls=base.carry.run_pulls,
        last_base_change=base.carry.last_base_change,
        pull_reviews=base.carry.pull_reviews,
    )
    mocker.patch.object(github, "carry_reads", return_value=counting)
    mocker.patch.object(
        github,
        "base_push_reads",
        side_effect=lambda slug, reads: dataclasses.replace(base, carry=reads),
    )
    got = cli._carry(
        "o/r", _pull(), ["bugbot"], [_run("neutral", SKIP_AT, SKIPPED)], OPENED
    )
    assert got is not None and got.over_base_push
    assert calls == [X]


# --- the gate ---------------------------------------------------------------


def _pull():
    return github.PullRef(
        7, HEAD, "main", OPENED, "feat/child", B_NEW, diff_base_ref=PARENT
    )


def test_the_gate_carries_over_a_base_force_push_when_the_rebase_carry_cannot(
    mocker,
):
    fake = Fake()
    mocker.patch.object(github, "carry_reads", return_value=fake.reads().carry)
    mocker.patch.object(github, "base_push_reads", return_value=fake.reads())
    got = cli._carry(
        "o/r", _pull(), ["bugbot"], [_run("neutral", SKIP_AT, SKIPPED)], OPENED
    )
    assert got is not None and got.over_base_push and got.from_head == X


def test_a_failed_read_in_the_gate_is_no_carry(mocker):
    fake = Fake()
    mocker.patch.object(github, "carry_reads", return_value=fake.reads().carry)
    mocker.patch.object(
        github, "base_push_reads", side_effect=github.GitHubError("HTTP 502")
    )
    assert (
        cli._carry(
            "o/r", _pull(), ["bugbot"], [_run("neutral", SKIP_AT, SKIPPED)], OPENED
        )
        is None
    )


def test_the_gate_verdict_says_the_base_moved_under_the_same_diff(mocker):
    fake = Fake()
    mocker.patch.object(github, "carry_reads", return_value=fake.reads().carry)
    mocker.patch.object(github, "base_push_reads", return_value=fake.reads())
    mocker.patch.object(github, "last_base_change", return_value=FORCED)
    mocker.patch.object(github, "review_threads", return_value={})
    mocker.patch.object(github, "list_issue_comments", return_value=[])
    mocker.patch.object(github, "current_actor_login", return_value=None)
    # A skip is no review: the gate reads every run on the head.
    mocker.patch.object(
        github, "signals_for", return_value=[_run("neutral", SKIP_AT, SKIPPED)]
    )
    decision = cli.evaluate(
        "o/r",
        _pull(),
        "cursor[bot]",
        gate_text=None,
        signals=[_run("neutral", SKIP_AT, SKIPPED)],
    )
    assert decision.outcome == SUCCESS, decision.summary
    assert "force-pushed since that review" in decision.summary


# --- the readers ------------------------------------------------------------

# The shape ``repos/{slug}/activity`` answers with (keys as served; values
# made up).
ACTIVITY_REPLY = [
    {
        "id": 2,
        "node_id": "RA_two",
        "before": B_REV,
        "after": B_NEW,
        "ref": f"refs/heads/{PARENT}",
        "timestamp": FORCED,
        "activity_type": "force_push",
        "actor": {"login": "someone", "type": "User"},
    },
    {
        "id": 1,
        "node_id": "RA_one",
        "before": "0" * 40,
        "after": B_REV,
        "ref": f"refs/heads/{PARENT}",
        "timestamp": CREATED,
        "activity_type": "branch_creation",
        "actor": {"login": "someone", "type": "User"},
    },
]


def test_activity_entries_read_newest_first():
    got = github.activity_from(list(reversed(ACTIVITY_REPLY)))
    assert [a.activity_type for a in got] == ["force_push", "branch_creation"]
    assert got[0] == carry.BranchActivity(FORCED, "force_push", B_REV, B_NEW)


@pytest.mark.parametrize(
    "reply",
    [
        {"message": "Not Found"},
        [{**ACTIVITY_REPLY[0], "after": None}],
        [{k: v for k, v in ACTIVITY_REPLY[0].items() if k != "timestamp"}],
        ["not an entry"],
    ],
)
def test_an_activity_reply_that_is_not_whole_raises(reply):
    with pytest.raises(github.GitHubError):
        github.activity_from(reply)


def test_the_activity_read_asks_for_one_page_of_the_branch(mocker):
    gh = mocker.patch.object(github, "gh_json", return_value=ACTIVITY_REPLY)
    got = github.branch_activity("o/r", PARENT)
    assert len(got) == 2
    (path,) = gh.call_args.args[0]
    assert path == ("repos/o/r/activity?ref=refs%2Fheads%2Ffeat%2Fparent&per_page=100")


def test_base_changes_keep_only_base_events_oldest_first(mocker):
    # The timeline's own shape for a force-push of the base.
    forced = {
        "event": "base_ref_force_pushed",
        "created_at": FORCED,
        "id": 3,
        "node_id": "BRFPE_x",
        "commit_id": None,
        "commit_url": None,
        "url": "https://api.github.invalid/events/3",
        "actor": {"login": "someone"},
        "performed_via_github_app": None,
    }
    pages = [
        [
            forced,
            {"event": "commented", "created_at": "2026-12-15T13:00:00Z"},
            {"event": "base_ref_changed", "created_at": "2026-12-15T13:41:00Z"},
        ]
    ]
    mocker.patch.object(github, "gh_json", return_value=pages)
    assert github.base_changes("o/r", 7) == [
        carry.BaseChange("2026-12-15T13:41:00Z", "base_ref_changed"),
        carry.BaseChange(FORCED, "base_ref_force_pushed"),
    ]


def test_a_compare_against_a_branch_quotes_its_name(mocker):
    gh = mocker.patch.object(
        github,
        "gh_json",
        return_value={
            "status": "ahead",
            "files": REBASED_FILES,
            "merge_base_commit": {"sha": MB_NOW},
        },
    )
    got = github.comparison("o/r", PARENT, HEAD)
    assert got == carry.Comparison(REBASED_FILES, MB_NOW)
    assert gh.call_args.args[0] == [f"repos/o/r/compare/feat%2Fparent...{HEAD}"]


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "ahead", "files": [REBASED_FILES[0], None]},
        {"status": "ahead", "files": REBASED_FILES},  # no merge base
        {"status": "ahead", "files": "x", "merge_base_commit": {"sha": MB_NOW}},
        {"files": REBASED_FILES, "merge_base_commit": {"sha": MB_NOW}},
    ],
)
def test_a_compare_reply_that_is_not_whole_raises(reply):
    with pytest.raises(github.GitHubError):
        github.comparison_from(reply)


@pytest.mark.parametrize(
    "pages", [[[{"event": "base_ref_force_pushed", "created_at": FORCED}], {}], {}]
)
def test_a_timeline_page_that_is_not_a_list_raises_for_the_carry_only(mocker, pages):
    mocker.patch.object(github, "gh_json", return_value=pages)
    with pytest.raises(github.GitHubError):
        github.base_changes("o/r", 7)
    github.last_base_change("o/r", 7)  # as it always has: no raise


def test_a_base_change_without_a_time_raises_for_the_carry_only():
    events = [
        {"event": "base_ref_changed", "created_at": None},
        {"event": "base_ref_force_pushed", "created_at": FORCED},
    ]
    with pytest.raises(github.GitHubError):
        github.base_changes_from(events, strict=True)
    # ``last_base_change`` reads the timeline as it always has.
    assert github.base_changes_from(events) == [
        carry.BaseChange(FORCED, "base_ref_force_pushed")
    ]


# The shape GraphQL answers ``Commit.file(path:)`` with (``mode`` an integer).
TREE_REPLY = {
    "data": {
        "repository": {
            "object": {
                "f0": {"oid": BLOB_HEAD, "mode": EXECUTABLE},
                "f1": {"oid": BLOB_BASE, "mode": REGULAR},
            }
        }
    }
}


def test_tree_entries_read_blob_and_mode_per_path(mocker):
    gh = mocker.patch.object(github, "gh_json", return_value=TREE_REPLY)
    got = github.tree_entries("o/r", X, ["run.sh", 'dir/odd "name".py'])
    assert got == {
        "run.sh": (BLOB_HEAD, EXECUTABLE),
        'dir/odd "name".py': (BLOB_BASE, REGULAR),
    }
    query = gh.call_args.args[0][2]
    assert 'f1: file(path: "dir/odd \\"name\\".py")' in query
    assert github.tree_entries("o/r", X, []) == {}


@pytest.mark.parametrize(
    "reply",
    [
        {"data": {"repository": {"object": {"f0": None}}}, "errors": [{}]},
        {"data": {"repository": {"object": {"f0": None}}}},
        {"data": {"repository": {"object": None}}},
        {"data": {"repository": {"object": {"f0": {"oid": BLOB_HEAD}}}}},
    ],
)
def test_a_tree_entry_that_cannot_be_read_raises(reply):
    with pytest.raises(github.GitHubError):
        github.tree_entries_from(reply, ["run.sh"])


def test_a_bug_in_the_base_push_carry_costs_the_carry_not_the_gate(mocker, capsys):
    fake = Fake()
    reads = fake.reads()

    def broken(base, head):
        raise TypeError("unexpected")

    mocker.patch.object(github, "carry_reads", return_value=reads.carry)
    mocker.patch.object(
        github,
        "base_push_reads",
        return_value=dataclasses.replace(reads, compare=broken),
    )
    got = cli._carry(
        "o/r", _pull(), ["bugbot"], [_run("neutral", SKIP_AT, SKIPPED)], OPENED
    )
    assert got is None
    assert "base-push-carry-error" in capsys.readouterr().err
