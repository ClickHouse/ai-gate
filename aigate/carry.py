"""Carry a clean Cursor Bugbot review over a rebase or a merge of the base.

Bugbot reviews a pull request's own change. After a rebase onto a newer base,
or a merge of the base into the branch, that leaves the change as it was, it
skips the new head ("no file changed since the last review", ``neutral``)
and never reviews it by itself. A check belongs to one commit, so the new
head has no review and a green pull request went back to waiting until a
person posted ``bugbot run``. ``carried_review`` stands the earlier clean
review in for it, only when all of these hold:

* Bugbot's runs on the head H that belong to this pull request are finished
  skips: Bugbot saw H and said the change is the one it last reviewed;
* those skips started after the pull request was opened and after its base
  last changed;
* every earlier head of THIS pull request is read (its force-push history
  and its commits, each read whole over at most
  ``github.PREVIOUS_HEADS_MAX_PAGES`` pages, at most ``MAX_CANDIDATES`` in
  all, their runs within ``READ_BUDGET_SECONDS``; more, or a list that cannot
  be read whole, is no carry);
* the head X Bugbot reviewed most recently has only clean reviews: every run
  there that reviewed anything concluded ``success`` (a finding, an unknown
  or a pending run there is no carry, and no other head is tried instead),
  and they started after the pull request was opened and after its base
  last changed;
* X is chosen among reviews that started before H's first skip (the skip
  compared against Bugbot's last review before it, not a later one);
* no other head has a red or unfinished review that started after X was
  first reviewed (so a re-run of an old clean head cannot jump a red one),
  and Bugbot posted no review on the pull request but a clean one since
  then (a squash or force-push can drop the commit a red review was on, but
  not the review);
* no Bugbot run on X names another pull request in its check suite's
  ``pull_requests``. GitHub often lists none for a commit a rebase moved
  away, so none is accepted; another pull request's number is no carry.

The skip is Bugbot's own statement that the change did not move: the gate
already trusts Bugbot's verdict on the change, and this trusts its word that
the change is the same. Bugbot compares against its last review of the pull
request, so the verdict that decides is that last review's: an older clean
head never stands in for a newer red one.

What is carried is the review's verdict on the same change. It now meets a
newer base that was not reviewed with it, as when GitHub merges an approved
pull request onto a moved base.

A force-push of the base (each pull request above the bottom of a rebased
stack gets one) is no carry here: ``base_push_carried_review`` covers it, by
proving the pull request's diff unchanged rather than trusting the skip.

Anything unreadable raises, and the caller treats that as no carry: the gate
waits for a review as before. The reads are passed in (``Reads``), so the
gate (``gh``) and the approver's proof (its own REST client) apply this one
rule.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .gate import SUCCESS, Signal, is_clean, is_no_review, is_reviewer_run, is_skipped
from .reviewers import REVIEWERS

# Earlier heads read; a pull request with more is no carry. Every earlier
# head is read, because any of them may hold a newer red review.
MAX_CANDIDATES = 100
# Seconds the reads of the earlier heads' runs may take; past this, no carry.
# Each head's runs are one paginated read (about 1.5 s), and the gate runs
# under the approver's 60 s subprocess limit with its own reads around this:
# a pull request with dozens of earlier heads would otherwise never finish
# and never publish a verdict. No carry is the gate's ordinary "waiting for
# Bugbot" (fail closed), as for a list that cannot be read whole.
READ_BUDGET_SECONDS = 15.0
# The reviewer whose skips this answers (the skip is Bugbot's wording).
CARRIED_REVIEWER = "bugbot"
# GitHub's compare endpoint lists at most this many files; fail closed at cap.
COMPARE_MAX_FILES = 300
# Maximum age between a parent PR merging into the target base and the child
# PR retargeting to that base, guarding against reused branch names.
RETARGET_PARENT_MAX_AGE_SECONDS = 24 * 3600
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@(.*)$")


@dataclass(frozen=True)
class Reads:
    """The GitHub reads ``carried_review`` needs, for one repository.

    A failed read raises.
    """

    # Every run of every check on a commit (not only the latest of each).
    signals: Callable[[str], list[Signal]]
    # This pull request's earlier heads, newest first (``number``, ``head``).
    previous_heads: Callable[[int, str], list[str]]
    # The ``pull_requests`` numbers of every Bugbot run on a commit, one set
    # per run (all runs, not only the latest).
    run_pulls: Callable[[str], list[frozenset[int]]]
    # When the pull request's base last changed (ISO 8601), or None.
    last_base_change: Callable[[int], str | None]
    # ``(submitted_at, clean)`` of every review Bugbot posted on the pull
    # request (``pulls/{n}/reviews``); these stay when a force-push or a
    # squash drops the commit a red review was on.
    pull_reviews: Callable[[int], list[tuple[str, bool]]]


def remembered(reads: Reads) -> Reads:
    """``reads`` that read each thing once: the two carries a gate run tries
    share their reads, and the second costs no calls or time budget."""
    memo: dict[tuple, object] = {}

    def once(name: str, fn: Callable) -> Callable:
        def call(*args):
            key = (name, *args)
            if key not in memo:
                memo[key] = fn(*args)
            return memo[key]

        return call

    return Reads(
        signals=once("signals", reads.signals),
        previous_heads=once("previous_heads", reads.previous_heads),
        run_pulls=once("run_pulls", reads.run_pulls),
        last_base_change=once("last_base_change", reads.last_base_change),
        pull_reviews=once("pull_reviews", reads.pull_reviews),
    )


@dataclass(frozen=True)
class Carried:
    """The review carried to the head, and where it came from."""

    signal: Signal
    from_head: str
    # Carried over a force-push of the base, on a diff proven unchanged
    # (``base_push_carried_review``).
    over_base_push: bool = False


def skipped_only(signals: list[Signal]) -> bool:
    """Whether Bugbot's only runs on the head are finished skips."""
    reviewer = REVIEWERS[CARRIED_REVIEWER]
    mine = [s for s in signals if is_reviewer_run(s, reviewer)]
    return bool(mine) and all(
        is_skipped(s) and s.conclusion != "pending" and s.completed_at for s in mine
    )


def _reviews(runs: list[Signal]) -> list[Signal]:
    """Bugbot's runs on a commit that reviewed something (not a cancel or skip)."""
    reviewer = REVIEWERS[CARRIED_REVIEWER]
    return [s for s in runs if is_reviewer_run(s, reviewer) and not is_no_review(s)]


def _last_clean_review(
    reads: Reads, *, number: int, head: str, skipped_at: str
) -> tuple[str, list[Signal]] | None:
    """The head Bugbot reviewed last before ``skipped_at``, and its reviews,
    when that history is spotless; None otherwise.

    Spotless: every review of that head is a finished clean one, no other head
    has a red or unfinished review that started after it was first reviewed,
    Bugbot posted no review on the pull request but a clean one since then,
    and no run on it names another pull request. Every earlier head is read
    (``MAX_CANDIDATES``, ``READ_BUDGET_SECONDS``); more is None.
    """
    head = head.lower()
    seen: set[str] = {head}
    reviewed: list[tuple[str, list[Signal]]] = []
    started = time.monotonic()
    for sha in reads.previous_heads(number, head):
        sha = str(sha or "").lower()
        if not sha or sha in seen:
            continue
        seen.add(sha)
        if len(seen) > MAX_CANDIDATES + 1:
            return None  # unread heads may hold a newer red review
        if time.monotonic() - started > READ_BUDGET_SECONDS:
            return None  # likewise: the rest are unread
        reviews = _reviews(reads.signals(sha))
        if reviews:
            reviewed.append((sha, reviews))
    before = [
        (h, [s for s in r if str(s.started_at or "") < skipped_at]) for h, r in reviewed
    ]
    before = [(h, r) for h, r in before if r]
    if not before:
        return None
    # Bugbot's skip compares against its last review of the pull request:
    # the head reviewed most recently decides, wherever it sits in the list,
    # so an older clean head never stands in for a newer red one.
    sha, _ = max(before, key=lambda r: max(str(s.started_at or "") for s in r[1]))
    reviews = dict(reviewed)[sha]
    if any(not is_clean(s) or not s.completed_at for s in reviews):
        return None
    # Nor may any head hold a red (or unfinished) review from after the chosen
    # head was first reviewed: a re-run of an old clean head must not make it
    # "the newest" over a red head pushed after it.
    first = min(str(s.started_at or "") for s in reviews)
    for other, runs in reviewed:
        if other != sha and any(
            (not is_clean(s) or not s.completed_at)
            and (not s.started_at or str(s.started_at) >= first)
            for s in runs
        ):
            return None
    # A red review on a commit no longer listed (squashed or force-pushed
    # away) still shows as Bugbot's review on the pull request.
    if any(not clean and at >= first for at, clean in reads.pull_reviews(number)):
        return None
    if any(not p <= frozenset({number}) for p in reads.run_pulls(sha)):
        return None
    return sha, reviews


def carried_review(
    reads: Reads,
    *,
    number: int,
    head: str,
    opened_at: str,
    required: list[str],
    signals: list[Signal],
) -> Carried | None:
    """The clean review of the earlier head Bugbot's skip refers to, or None.

    ``signals`` are the head's runs that belong to this pull request (after
    it was opened and after its base last changed).
    """
    if CARRIED_REVIEWER not in required or not skipped_only(signals):
        return None
    changed = reads.last_base_change(number)
    not_before = changed if changed and changed > opened_at else opened_at
    reviewer = REVIEWERS[CARRIED_REVIEWER]
    # The skip must be about this pull request as it is now: a skip from
    # before its base last changed answers a different comparison.
    if any(
        not s.started_at or str(s.started_at) < not_before
        for s in signals
        if is_reviewer_run(s, reviewer)
    ):
        return None
    # Bugbot's skip compares against its last review before the skip: a review
    # that came later (a head pushed after the skip) is not what it compared.
    skipped_at = min(str(s.started_at) for s in signals if is_reviewer_run(s, reviewer))
    found = _last_clean_review(reads, number=number, head=head, skipped_at=skipped_at)
    if found is None:
        return None
    sha, reviews = found
    if any(not s.started_at or str(s.started_at) < not_before for s in reviews):
        return None
    clean = max(reviews, key=lambda s: str(s.completed_at))
    return Carried(
        signal=Signal(
            app_slug=reviewer.app_slug,
            name=reviewer.check_name,
            conclusion=SUCCESS,
            started_at=clean.started_at,
            completed_at=clean.completed_at,
            app_id=clean.app_id,
            summary=(
                f"Carried from {sha[:12]}: Bugbot skipped this head as "
                "unchanged since that clean review.\n"
                "**Final Result:** Bugbot completed review - no issues found.\n"
            ),
        ),
        from_head=sha,
    )


# --- Diff-proven carry across a force-push of the base -----------------------
#
# A stack is rebased by force-pushing every branch in it: each pull request
# above the bottom gets ``base_ref_force_pushed`` on its timeline, and Bugbot
# skips its new head. ``carried_review`` refuses a review from before a base
# change, rightly: rewriting the base can widen the pull request's diff
# without moving its head. Here the gate proves the diff did not widen
# instead of trusting the skip alone.

# Base branch activities read (one page, newest first) when looking for its
# tip at the time of a review; a review older than the page is no carry.
BRANCH_ACTIVITY_PAGE = 100
# Tips compared at most for one review; more is no carry.
MAX_BASE_TIPS = 4
# Files in the pull request's diff whose blobs are read on each side; a
# larger diff is no carry.
MAX_PROVEN_FILES = 100


@dataclass(frozen=True)
class BaseChange:
    """One base change on the pull request's timeline (``BASE_CHANGE_EVENTS``)."""

    created_at: str
    event: str


@dataclass(frozen=True)
class BranchActivity:
    """One entry of ``repos/{slug}/activity`` for a branch: a push of any kind,
    a merge, a creation or a deletion, with the tip before and after it."""

    timestamp: str
    activity_type: str
    before: str
    after: str


@dataclass(frozen=True)
class Comparison:
    """``compare/{base}...{head}``: its files, and the merge base they are
    the diff from."""

    files: list[dict]
    merge_base: str


@dataclass(frozen=True)
class BasePushReads:
    """Reads ``base_push_carried_review`` needs, extending ``Reads``.

    A failed or incomplete read raises.
    """

    carry: Reads
    # Every base change on the pull request's timeline.
    base_changes: Callable[[int], list[BaseChange]]
    # The newest ``BRANCH_ACTIVITY_PAGE`` activities on ``ref`` (a branch
    # name), newest first: one page of ``repos/{slug}/activity``.
    branch_activity: Callable[[str], list[BranchActivity]]
    # ``compare/{base}...{head}`` (a sha or a branch name for ``base``), or
    # None when GitHub has no such comparison.
    compare: Callable[[str, str], Comparison | None]
    # ``(blob oid, mode)`` of each of ``paths`` in commit ``sha``; raises when
    # one is missing.
    tree_entries: Callable[[str, list[str]], dict[str, tuple[str, int]]]


_SHA = re.compile(r"^[0-9a-f]{40}$")
_NO_SHA = "0" * 40


def _base_tips_at(
    activity: list[BranchActivity], start: float, end: float
) -> list[str] | None:
    """Every tip of the base a review may have read between ``start`` and
    ``end`` (epoch seconds).

    ``activity`` is the newest page, newest first. The tip before the window,
    and the tips before and after each push inside it (GitHub does not say
    which one the review read). Without an entry before the window, the
    oldest entry in it must be the branch's creation: otherwise the tip
    before it is unknown. None then, on a deletion in the window, on anything
    that is not a commit, or on more than ``MAX_BASE_TIPS``.
    """
    before: BranchActivity | None = None
    window: list[BranchActivity] = []
    for a in activity:
        at = _iso_epoch(a.timestamp)
        if at is None:
            return None
        if at < start:
            if before is None or a.timestamp > before.timestamp:
                before = a
        elif at <= end:
            window.append(a)
    shas: list[str] = []
    if before is not None:
        if before.activity_type != "branch_deletion":
            shas.append(before.after)
    else:
        # No entry before the window: only the branch's own creation in it
        # says there was no tip before; anything else leaves that tip unread.
        oldest = min(window, key=lambda a: a.timestamp) if window else None
        if (
            oldest is None
            or oldest.activity_type != "branch_creation"
            or len(activity) >= BRANCH_ACTIVITY_PAGE
        ):
            return None
    for a in window:
        if a.activity_type == "branch_deletion":
            return None
        if a.activity_type != "branch_creation":
            shas.append(a.before)
        shas.append(a.after)
    shas = [t.lower() for t in shas]
    if not shas or any(not _SHA.match(t) or t == _NO_SHA for t in shas):
        return None
    shas = list(dict.fromkeys(shas))
    return shas if len(shas) <= MAX_BASE_TIPS else None


def _sides(files: list[dict]) -> tuple[list[str], list[str]] | None:
    """The paths a diff's files have on its base side and on its head side
    (an added file has none on the base side, a removed one none on the head
    side); None when the diff is larger than ``MAX_PROVEN_FILES`` or a file
    has a status this does not know."""
    if len(files) > MAX_PROVEN_FILES:
        return None
    base: list[str] = []
    head: list[str] = []
    for f in files:
        name = f.get("filename")
        prev = f.get("previous_filename") or name
        status = f.get("status")
        if not isinstance(name, str) or not isinstance(prev, str):
            return None
        if status == "added":
            head.append(name)
        elif status == "removed":
            base.append(name)
        elif status in ("modified", "changed", "renamed", "copied"):
            base.append(prev)
            head.append(name)
        else:
            return None
    return sorted(set(base)), sorted(set(head))


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def base_push_carried_review(
    reads: BasePushReads,
    *,
    number: int,
    head: str,
    opened_at: str,
    required: list[str],
    signals: list[Signal],
    base_ref: str | None,
    head_ref: str | None = None,
) -> Carried | None:
    """The clean review of an earlier head, carried over force-pushes of the
    base, when the pull request's own diff is proven unchanged; or None.

    ``signals`` are the head's runs since the pull request was opened;
    ``base_ref`` and ``head_ref`` are its diff base and head branch. All of
    these must hold, on top of ``_last_clean_review``'s spotless history:

    * Bugbot's runs on the head are finished skips, all since it was opened;
    * the reviewed head X was this pull request's own: pushed as the tip of
      its head branch (the branch's activity log), every Bugbot run on it
      naming this pull request, and reviewed after it was opened;
    * the window the review may have read the base in opens when X was first
      pushed to the head branch (no review of X can read the base before X
      exists; that push must come before the review started, and the head
      branch's page must reach back to it), and closes when the review
      finished. No retarget since X was pushed, and every base change since
      the review started is a force-push of the base after it finished;
    * the base's tips the review may have read are read from the branch's own
      activity log, not guessed: an ordinary push to the base leaves no event
      on the pull request (``_base_tips_at``);
    * for every such tip B, ``compare(B...X)`` and ``compare(base...head)``
      list the same files with the same patches (``patches_equivalent``), and
      every one of those files has the same blob and mode on the base side
      (the two merge bases) and on the head side (X and the head). A patch
      alone does not say where in the file it applies, nor a mode change.

    So each file the pull request changes is byte for byte what it was when
    Bugbot reviewed the change clean, before and after it. What changed is
    the rest of the base, which its own pull request reviews. Anything
    unreadable raises; the caller treats that as no carry.
    """
    if CARRIED_REVIEWER not in required or not base_ref or not head_ref:
        return None
    if not skipped_only(signals):
        return None
    reviewer = REVIEWERS[CARRIED_REVIEWER]
    mine = [s for s in signals if is_reviewer_run(s, reviewer)]
    if any(not s.started_at or str(s.started_at) < opened_at for s in mine):
        return None
    skipped_at = min(str(s.started_at) for s in mine)
    changes = reads.base_changes(number)
    # Every change since the review must be a force-push of the base, so the
    # last one is: anything else is no carry before any history is read.
    if not changes or changes[-1].event != "base_ref_force_pushed":
        return None
    found = _last_clean_review(
        reads.carry, number=number, head=head, skipped_at=skipped_at
    )
    if found is None:
        return None
    sha, reviews = found
    if any(not s.started_at or str(s.started_at) < opened_at for s in reviews):
        return None
    # A review that names no pull request may be another one's (closing a
    # pull request empties the association): X must be this one's.
    runs = reads.carry.run_pulls(sha)
    if not runs or any(number not in p for p in runs):
        return None
    head_activity = reads.branch_activity(head_ref)
    if len(head_activity) >= BRANCH_ACTIVITY_PAGE:
        return None  # X's first push may be past the page
    pushes = [a.timestamp for a in head_activity if a.after.lower() == sha]
    if not pushes:
        return None
    first = min(str(s.started_at) for s in reviews)
    last = max(str(s.completed_at) for s in reviews)
    begun, end, pushed = _iso_epoch(first), _iso_epoch(last), _iso_epoch(min(pushes))
    if begun is None or end is None or pushed is None or pushed > begun:
        return None  # X arrived after its review began: not this one's
    # The review read the base no earlier than X's first push, and a retarget
    # since then leaves which base it compared against unknown.
    start = pushed
    retarget_from = _iso(pushed)
    if any(
        c.event != "base_ref_force_pushed" and c.created_at >= retarget_from
        for c in changes
    ):
        return None
    since = [c for c in changes if c.created_at >= first]
    if not since or any(c.created_at <= last for c in since):
        return None  # None since is carried_review's case; during it, unknown
    tips = _base_tips_at(reads.branch_activity(base_ref), start, end)
    if tips is None:
        return None
    now = reads.compare(base_ref, head.lower())
    sides = _sides(now.files) if now is not None else None
    if now is None or sides is None or not _SHA.match(now.merge_base):
        return None
    reviewed_bases: list[str] = []
    for tip in tips:
        reviewed = reads.compare(tip, sha)
        if reviewed is None or not _SHA.match(reviewed.merge_base):
            return None
        same, _ = patches_equivalent(reviewed.files, now.files, allow_subset=False)
        if not same:
            return None
        reviewed_bases.append(reviewed.merge_base)
    # The same files and patches; now the same files, byte for byte and mode
    # for mode, on each side.
    base_paths, head_paths = sides
    if reads.tree_entries(sha, head_paths) != reads.tree_entries(
        head.lower(), head_paths
    ):
        return None
    base_now = reads.tree_entries(now.merge_base, base_paths)
    for base in dict.fromkeys(reviewed_bases):
        if reads.tree_entries(base, base_paths) != base_now:
            return None
    clean = max(reviews, key=lambda s: str(s.completed_at))
    # It stands in from the later of the skip and the last base change, so
    # every reader that counts runs from the base's last change counts it.
    at = max(skipped_at, max(c.created_at for c in since))
    return Carried(
        signal=Signal(
            app_slug=reviewer.app_slug,
            name=reviewer.check_name,
            conclusion=SUCCESS,
            started_at=at,
            completed_at=max(at, str(clean.completed_at)),
            app_id=clean.app_id,
            summary=(
                f"Carried from {sha[:12]} over a force-push of the base: every "
                "file the pull request changes is byte for byte what Bugbot "
                "reviewed, before and after.\n"
                "**Final Result:** Bugbot completed review - no issues found.\n"
            ),
        ),
        from_head=sha,
        over_base_push=True,
    )


# --- Diff-invariant carry across a parent-merge retarget --------------------


@dataclass(frozen=True)
class BaseChangeDetail:
    """Latest base-change event from GraphQL with branch names.

    ``previous_change_at`` is the timestamp of the most recent base change or
    base force-push strictly before ``created_at`` (``None`` when ``created_at``
    is the pull request's only base event). Any review from before
    ``previous_change_at`` reviewed a different base than ``old_base_ref``
    (e.g. an attacker-chosen base before an intermediate retarget) and must
    never carry.
    """

    created_at: str
    old_base_ref: str
    new_base_ref: str
    previous_change_at: str | None = None


@dataclass(frozen=True)
class MergedParent:
    """A closed, merged parent PR whose head branch was ``old_base_ref``."""

    number: int
    head_sha: str
    landing_branch: str
    merged_at: str


@dataclass(frozen=True)
class RetargetReads:
    """Reads ``retarget_carried_review`` needs, extending ``Reads``."""

    carry: Reads
    # Latest base-change event with branch names, or None.
    last_base_change_detail: Callable[[int], BaseChangeDetail | None]
    # Closed, merged PRs whose head branch was ``old_base_ref``.
    merged_parent_pulls: Callable[[str], list[MergedParent]]
    # ``(status, files)`` from ``repos/{slug}/compare/{base}...{head}``.
    compare: Callable[[str, str], tuple[str, list[dict]] | None]


@dataclass(frozen=True)
class RetargetCarryResult:
    """Outcome of ``retarget_carried_review``, suitable for shadow logging."""

    carried: Carried | None
    would_carry: bool
    reason: str
    old_base_ref: str | None = None
    parent_pr: int | None = None
    from_head: str | None = None


def normalize_patch(patch: str) -> str:
    """Strip only ``@@ -a,b +c,d @@`` line numbers; keep every diff & context line."""
    out: list[str] = []
    for line in patch.splitlines():
        m = _HUNK_HEADER.match(line)
        if m:
            out.append("@@" + m.group(1))
        else:
            out.append(line)
    return "\n".join(out)


def patches_equivalent(
    old_files: list[dict],
    new_files: list[dict],
    *,
    allow_subset: bool = False,
) -> tuple[bool, str]:
    """Return ``(equivalent, reason)`` for two GitHub compare file lists.

    Fails closed on empty lists, lists at ``COMPARE_MAX_FILES`` (300),
    malformed entries, or files missing ``patch`` (except added/removed files
    whose blob ``sha`` matches).
    """
    if not old_files or not new_files:
        return False, "empty-file-list"
    if len(old_files) >= COMPARE_MAX_FILES or len(new_files) >= COMPARE_MAX_FILES:
        return False, "over-compare-cap"

    def index(files: list[dict]) -> dict[tuple[str, str, str], dict] | None:
        by_key: dict[tuple[str, str, str], dict] = {}
        for f in files:
            if not isinstance(f, dict):
                return None
            name = f.get("filename")
            status = f.get("status")
            if not isinstance(name, str) or not name or not isinstance(status, str):
                return None
            prev = f.get("previous_filename")
            prev_s = prev if isinstance(prev, str) else ""
            key = (name, prev_s, status)
            if key in by_key:
                return None
            by_key[key] = f
        return by_key

    old_map = index(old_files)
    new_map = index(new_files)
    if old_map is None or new_map is None:
        return False, "malformed-compare-files"

    if allow_subset:
        if not set(new_map) <= set(old_map):
            return False, "new-files-entered-diff"
    elif set(new_map) != set(old_map):
        return False, "file-set-mismatch"

    for key, nf in new_map.items():
        of = old_map[key]
        op = of.get("patch")
        np = nf.get("patch")
        if isinstance(op, str) and isinstance(np, str):
            if normalize_patch(op) != normalize_patch(np):
                return False, f"patch-mismatch:{key[0]}"
        else:
            status = key[2]
            osha = of.get("sha")
            nsha = nf.get("sha")
            if (
                status in ("added", "removed")
                and isinstance(osha, str)
                and osha
                and osha == nsha
            ):
                continue
            return False, f"missing-patch:{key[0]}"
    return True, "ok"


def _iso_epoch(stamp: str) -> float | None:
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo is not None else None


def _unique_merged_parent(
    parents: list[MergedParent], target_base: str, changed_at: str
) -> tuple[MergedParent | None, str]:
    changed_epoch = _iso_epoch(changed_at)
    if changed_epoch is None:
        return None, "unparseable-base-change-time"
    matched: list[MergedParent] = []
    for p in parents:
        if p.landing_branch != target_base or not p.head_sha:
            continue
        merged_epoch = _iso_epoch(p.merged_at)
        if merged_epoch is None:
            continue
        delta = changed_epoch - merged_epoch
        if 0 <= delta <= RETARGET_PARENT_MAX_AGE_SECONDS:
            matched.append(p)
    if not matched:
        return None, "parent-not-merged"
    if len(matched) > 1:
        return None, "ambiguous-parent-branch"
    return matched[0], "ok"


def retarget_carried_review(
    reads: RetargetReads,
    *,
    number: int,
    head: str,
    opened_at: str,
    required: list[str],
    signals: list[Signal],
    current_base_ref: str,
    current_base_sha: str | None,
) -> RetargetCarryResult:
    """Prove a clean pre-retarget Bugbot review carries across a parent merge.

    Supports both:
    - No-rebase path (``H == X``, FF/merge-commit parent merge): the parent's
      head is an ancestor of ``current_base_sha`` and ``compare(main, H)`` is a
      patch-equivalent subset of ``compare(old_base_sha, H)``.
    - Rebased path (``H != X``, squash-merge/rebase parent merge): Bugbot
      skipped ``H`` after the retarget, the prior reviewed head ``X`` has only
      clean reviews in ``[opened_at, changed_at)``, and
      ``compare(old_base_sha, X)`` matches ``compare(main, H)`` file-for-file.

    Never relaxes trust-root/escalation checks (evaluated on ``main...H``).
    """
    if CARRIED_REVIEWER not in required:
        return RetargetCarryResult(None, False, "bugbot-not-required")
    if not current_base_sha:
        return RetargetCarryResult(None, False, "no-current-base-sha")

    detail = reads.last_base_change_detail(number)
    if detail is None:
        return RetargetCarryResult(None, False, "no-base-change-detail")
    if detail.created_at <= opened_at:
        return RetargetCarryResult(None, False, "base-change-predates-pr")
    if detail.new_base_ref != current_base_ref:
        return RetargetCarryResult(
            None, False, "base-mismatch", old_base_ref=detail.old_base_ref
        )
    if not detail.old_base_ref or detail.old_base_ref == detail.new_base_ref:
        return RetargetCarryResult(
            None, False, "same-old-and-new-base", old_base_ref=detail.old_base_ref
        )

    parent, why = _unique_merged_parent(
        reads.merged_parent_pulls(detail.old_base_ref),
        current_base_ref,
        detail.created_at,
    )
    if parent is None:
        return RetargetCarryResult(None, False, why, old_base_ref=detail.old_base_ref)

    reviewer = REVIEWERS[CARRIED_REVIEWER]
    head_l = head.lower()
    bugbot_signals = [s for s in signals if is_reviewer_run(s, reviewer)]
    post_retarget = [
        s
        for s in bugbot_signals
        if s.started_at is not None and str(s.started_at) >= detail.created_at
    ]

    # Path 1: No-rebase (H == X) after FF/merge-commit parent merge.
    pre_retarget_reviews = [
        s
        for s in _reviews(bugbot_signals)
        if s.started_at is not None
        and opened_at <= str(s.started_at) < detail.created_at
    ]
    if not post_retarget and pre_retarget_reviews:
        if detail.previous_change_at and any(
            str(s.started_at) <= detail.previous_change_at for s in pre_retarget_reviews
        ):
            return RetargetCarryResult(
                None,
                False,
                "review-predates-previous-base-change",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        if any(not is_clean(s) or not s.completed_at for s in pre_retarget_reviews):
            return RetargetCarryResult(
                None,
                False,
                "pre-retarget-not-clean",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        first = min(str(s.started_at) for s in pre_retarget_reviews)
        if any(
            not clean and at >= first for at, clean in reads.carry.pull_reviews(number)
        ):
            return RetargetCarryResult(
                None,
                False,
                "red-pull-review-since",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        if any(not p <= frozenset({number}) for p in reads.carry.run_pulls(head_l)):
            return RetargetCarryResult(
                None,
                False,
                "shared-run-pulls",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        ancestry = reads.compare(parent.head_sha, current_base_sha)
        if ancestry is None or ancestry[0] not in ("ahead", "identical"):
            return RetargetCarryResult(
                None,
                False,
                "parent-not-ancestor-of-base",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        old_cmp = reads.compare(parent.head_sha, head_l)
        new_cmp = reads.compare(current_base_sha, head_l)
        if old_cmp is None or new_cmp is None:
            return RetargetCarryResult(
                None,
                False,
                "compare-unavailable",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        eq, reason = patches_equivalent(old_cmp[1], new_cmp[1], allow_subset=True)
        if not eq:
            return RetargetCarryResult(
                None,
                False,
                reason,
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=head_l,
            )
        clean = max(pre_retarget_reviews, key=lambda s: str(s.completed_at))
        return RetargetCarryResult(
            carried=Carried(
                signal=Signal(
                    app_slug=reviewer.app_slug,
                    name=reviewer.check_name,
                    conclusion=SUCCESS,
                    started_at=detail.created_at,
                    completed_at=clean.completed_at,
                    app_id=clean.app_id,
                    summary=(
                        f"Carried across retarget from {detail.old_base_ref} "
                        f"(merged #{parent.number}) with identical diff.\n"
                        "**Final Result:** Bugbot completed review - no issues found.\n"
                    ),
                ),
                from_head=head_l,
            ),
            would_carry=True,
            reason="no-rebase-equivalent",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=head_l,
        )

    # Path 2: Rebased onto new base after retarget (H != X, Bugbot skipped H).
    if not skipped_only(post_retarget):
        return RetargetCarryResult(
            None,
            False,
            "not-skipped-after-retarget",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
        )
    skipped_at = min(
        str(s.started_at) for s in post_retarget if is_reviewer_run(s, reviewer)
    )
    seen: set[str] = {head_l}
    reviewed: list[tuple[str, list[Signal]]] = []
    started = time.monotonic()
    for sha in reads.carry.previous_heads(number, head_l):
        sha = str(sha or "").lower()
        if not sha or sha in seen:
            continue
        seen.add(sha)
        if len(seen) > MAX_CANDIDATES + 1:
            return RetargetCarryResult(
                None,
                False,
                "too-many-previous-heads",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
            )
        if time.monotonic() - started > READ_BUDGET_SECONDS:
            return RetargetCarryResult(
                None,
                False,
                "read-budget-exceeded",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
            )
        runs = _reviews(reads.carry.signals(sha))
        if runs:
            reviewed.append((sha, runs))
    before = [
        (h, [s for s in r if str(s.started_at or "") < skipped_at]) for h, r in reviewed
    ]
    before = [(h, r) for h, r in before if r]
    if not before:
        return RetargetCarryResult(
            None,
            False,
            "no-prior-reviewed-head",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
        )
    sha, _ = max(before, key=lambda r: max(str(s.started_at or "") for s in r[1]))
    runs = dict(reviewed)[sha]
    if any(not is_clean(s) or not s.completed_at for s in runs):
        return RetargetCarryResult(
            None,
            False,
            "prior-head-not-clean",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    first = min(str(s.started_at or "") for s in runs)
    for other, other_runs in reviewed:
        if other != sha and any(
            (not is_clean(s) or not s.completed_at)
            and (not s.started_at or str(s.started_at) >= first)
            for s in other_runs
        ):
            return RetargetCarryResult(
                None,
                False,
                "newer-red-head",
                old_base_ref=detail.old_base_ref,
                parent_pr=parent.number,
                from_head=sha,
            )
    if any(
        not s.started_at
        or str(s.started_at) < opened_at
        or str(s.started_at) >= detail.created_at
        for s in runs
    ):
        return RetargetCarryResult(
            None,
            False,
            "review-not-pre-retarget",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    if detail.previous_change_at and any(
        str(s.started_at) <= detail.previous_change_at for s in runs
    ):
        return RetargetCarryResult(
            None,
            False,
            "review-predates-previous-base-change",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    if any(not clean and at >= first for at, clean in reads.carry.pull_reviews(number)):
        return RetargetCarryResult(
            None,
            False,
            "red-pull-review-since",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    if any(not p <= frozenset({number}) for p in reads.carry.run_pulls(sha)):
        return RetargetCarryResult(
            None,
            False,
            "shared-run-pulls",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    old_cmp = reads.compare(parent.head_sha, sha)
    new_cmp = reads.compare(current_base_sha, head_l)
    if old_cmp is None or new_cmp is None:
        return RetargetCarryResult(
            None,
            False,
            "compare-unavailable",
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    eq, reason = patches_equivalent(old_cmp[1], new_cmp[1], allow_subset=False)
    if not eq:
        return RetargetCarryResult(
            None,
            False,
            reason,
            old_base_ref=detail.old_base_ref,
            parent_pr=parent.number,
            from_head=sha,
        )
    clean = max(runs, key=lambda s: str(s.completed_at))
    return RetargetCarryResult(
        carried=Carried(
            signal=Signal(
                app_slug=reviewer.app_slug,
                name=reviewer.check_name,
                conclusion=SUCCESS,
                started_at=skipped_at,
                completed_at=clean.completed_at,
                app_id=clean.app_id,
                summary=(
                    f"Carried from {sha[:12]} across retarget from "
                    f"{detail.old_base_ref} (merged #{parent.number}) with "
                    "identical patch.\n"
                    "**Final Result:** Bugbot completed review - no issues found.\n"
                ),
            ),
            from_head=sha,
        ),
        would_carry=True,
        reason="rebased-patch-equivalent",
        old_base_ref=detail.old_base_ref,
        parent_pr=parent.number,
        from_head=sha,
    )
