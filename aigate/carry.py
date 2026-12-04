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

Anything unreadable raises, and the caller treats that as no carry: the gate
waits for a review as before. The reads are passed in (``Reads``), so the
gate (``gh``) and the approver's proof (its own REST client) apply this one
rule.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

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


@dataclass(frozen=True)
class Carried:
    """The review carried to the head, and where it came from."""

    signal: Signal
    from_head: str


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
    if any(not s.started_at or str(s.started_at) < not_before for s in reviews):
        return None
    # A red review on a commit no longer listed (squashed or force-pushed
    # away) still shows as Bugbot's review on the pull request.
    if any(not clean and at >= first for at, clean in reads.pull_reviews(number)):
        return None
    if any(not p <= frozenset({number}) for p in reads.run_pulls(sha)):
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
