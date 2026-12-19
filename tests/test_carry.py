"""Carrying a clean Bugbot review over a rebase or a merge of the base."""

from __future__ import annotations

import types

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
UNPOSTED = "**Final Result:** Bugbot completed review but failed to post 1 issue.\n"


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


@pytest.mark.parametrize("conclusion", ["neutral", "failure", "success"])
def test_an_unposted_run_is_not_a_skip_so_nothing_carries(conclusion):
    # A stated unposted count reviewed this commit. It is not a skip, so an
    # older clean review is not carried over it.
    assert (
        _carry(
            Fake(),
            head_runs=[_run(conclusion, "2026-12-03T10:00:00Z", UNPOSTED)],
        )
        is None
    )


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


def _oid(kind: str, i: int) -> str:
    """A 40-hex oid: ``kind`` is one hex digit naming the list."""
    return f"{kind}{i:039x}"


HEAD_OID = "b" * 40


class _Pages:
    """GitHub's two connections behind ``PREVIOUS_HEADS_QUERY``: ``last`` 100
    before a cursor, oldest first within a page, and a list left out of the
    reply when its ``@include`` flag is false (the real reply's shape).
    filteredCount counts the force-pushes before the cursor; a commits
    totalCount is the whole list (both as GitHub answers)."""

    def __init__(self, forced, commits, page=100, head=HEAD_OID):
        # A pull request's commit list always ends with its head.
        commits = list(commits)
        if isinstance(head, str) and head not in commits:
            commits.append(head)
        self.lists = {"timelineItems": list(forced), "commits": commits}
        self.page = page
        self.head = head
        self.base = "main"
        self.base_oid = "e" * 40
        self.calls = []

    def _conn(self, key, before):
        items = self.lists[key]
        end = len(items) if before is None else int(before)
        start = max(0, end - self.page)
        if key == "timelineItems":
            counts = {"filteredCount": end, "totalCount": len(items) + 80}
            field = "beforeCommit"
        else:
            counts = {"totalCount": len(items)}
            field = "commit"
        return {
            **counts,
            "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
            "nodes": [{field: {"oid": oid}} for oid in items[start:end]],
        }

    def __call__(self, variables):
        self.calls.append(dict(variables))
        pull = {
            "headRefOid": self.head,
            "baseRefName": self.base,
            "baseRefOid": self.base_oid,
            "forcedNow": {"filteredCount": len(self.lists["timelineItems"])},
        }
        if variables["forced"]:
            pull["timelineItems"] = self._conn(
                "timelineItems", variables.get("forcedBefore")
            )
        if variables["commits"]:
            pull["commits"] = self._conn("commits", variables.get("commitsBefore"))
        return {"data": {"repository": {"pullRequest": pull}}}


def test_previous_heads_alternate_force_pushes_and_commits_newest_first():
    from aigate import github

    f1, f2, f3 = (_oid("f", i) for i in (1, 2, 3))
    c1, c2 = (_oid("c", i) for i in (1, 2))
    fetch = _Pages([f1, f2, f3], [c1, c2, HEAD_OID])
    assert github.read_previous_heads(fetch, HEAD_OID) == [f3, c2, f2, c1, f1]
    assert len(fetch.calls) == 2  # one page and the confirming read


def test_force_pushes_over_a_page_are_read_over_two_pages():
    # Over a page of force-pushes used to fail closed and keep the green from
    # carrying. Force-pushes that keep returning to a few heads (a branch
    # reset back and forth) are many events but few distinct heads.
    from aigate import github

    distinct = [_oid("f", i) for i in range(4)]
    forced = [distinct[i % 4] for i in range(170)]
    commits = [_oid("c", i) for i in range(7)]
    fetch = _Pages(forced, commits)
    heads = github.read_previous_heads(fetch, HEAD_OID)
    assert len(fetch.calls) == 3  # two pages and the confirming read
    assert set(heads) == set(distinct) | set(commits)
    assert heads[:2] == [forced[-1], commits[-1]]  # newest first
    # A finished list is not asked for again; the cursor pages backwards.
    assert [c["commits"] for c in fetch.calls] == [True, False, False]
    assert fetch.calls[1]["forcedBefore"] == "70"
    assert fetch.calls[2] == {"forced": False, "commits": False}
    assert "commitsBefore" not in fetch.calls[1]


def test_a_long_commit_list_is_read_over_several_pages():
    from aigate import github

    commits = [_oid("c", i) for i in range(150)]
    fetch = _Pages([], commits)
    heads = github.read_previous_heads(fetch, HEAD_OID)
    assert set(heads) == set(commits) and len(fetch.calls) == 3
    # 151 with the head: page one is 51..150.
    assert [c.get("commitsBefore") for c in fetch.calls] == [None, "51", None]
    assert [c["forced"] for c in fetch.calls] == [True, False, False]


@pytest.mark.parametrize("key", ["timelineItems", "commits"])
def test_a_list_longer_than_the_page_limit_fails_closed_at_once(key):
    # Known from the first page's count: no page past it is asked for. For
    # commits this also covers GitHub's 250-commit cap.
    from aigate import github

    limit = github.PREVIOUS_HEADS_MAX_PAGES * github.PREVIOUS_HEADS_PAGE
    kind = "f" if key == "timelineItems" else "c"
    long = [_oid(kind, i) for i in range(limit + 1)]
    forced, commits = (long, []) if key == "timelineItems" else ([], long)
    fetch = _Pages(forced, commits)
    with pytest.raises(github.GitHubError, match="longer than"):
        github.read_previous_heads(fetch, HEAD_OID)
    assert len(fetch.calls) == 1


def test_an_oversized_page_fails_closed():
    from aigate import github

    fetch = _Pages([_oid("f", i) for i in range(101)], [], page=101)
    with pytest.raises(github.GitHubError, match="longer than"):
        github.read_previous_heads(fetch, HEAD_OID)


def test_a_pull_request_that_moves_while_it_is_read_fails_closed():
    # A rebase between pages can keep the counts but shift the positional
    # cursors: the head it leaves behind shows that it moved.
    from aigate import github

    pages = _Pages([], [_oid("c", i) for i in range(150)])

    def moved_later(variables):
        reply = pages(variables)
        if len(pages.calls) > 1:
            reply["data"]["repository"]["pullRequest"]["headRefOid"] = "d" * 40
        return reply

    with pytest.raises(github.GitHubError, match="head is"):
        github.read_previous_heads(moved_later, HEAD_OID)


@pytest.mark.parametrize("reported", [None, "d" * 40, 7])
def test_a_reply_for_another_head_fails_closed(reported):
    from aigate import github

    fetch = _Pages([], [_oid("c", 1)], head=reported)
    with pytest.raises(github.GitHubError, match="head is"):
        github.read_previous_heads(fetch, HEAD_OID)


def test_a_force_push_away_and_back_between_pages_fails_closed():
    # H -> R -> H between pages: the head and the counts before the cursor
    # are unchanged, so only the whole force-push count shows that R, an
    # earlier head that may hold a red review, was never read.
    from aigate import github

    pages = _Pages([_oid("f", i) for i in range(150)], [])

    def round_trip(variables):
        reply = pages(variables)
        if len(pages.calls) == 1:
            pages.lists["timelineItems"] += ["d" * 40, HEAD_OID]
        return reply

    with pytest.raises(github.GitHubError, match="force-pushed while it was read"):
        github.read_previous_heads(round_trip, HEAD_OID)


def test_a_force_push_while_only_commits_are_paged_fails_closed():
    # The force-pushes finished on page one; a round trip before page two
    # (which reads only commits) still shows in the whole force-push count.
    from aigate import github

    pages = _Pages([_oid("f", 1)], [_oid("c", i) for i in range(150)])

    def round_trip(variables):
        reply = pages(variables)
        if len(pages.calls) == 1:
            pages.lists["timelineItems"] += ["d" * 40, HEAD_OID]
        return reply

    with pytest.raises(github.GitHubError, match="force-pushed while it was read"):
        github.read_previous_heads(round_trip, HEAD_OID)
    assert pages.calls[1]["forced"] is False


@pytest.mark.parametrize("pages_needed", [1, 2])
def test_a_first_page_count_short_of_the_whole_fails_closed(pages_needed):
    # forcedNow and the first page are one reply: they must agree.
    from aigate import github

    n = 3 if pages_needed == 1 else 150
    pages = _Pages([_oid("f", i) for i in range(n)], [_oid("c", 1)])

    def ahead(variables):
        reply = pages(variables)
        reply["data"]["repository"]["pullRequest"]["forcedNow"]["filteredCount"] += 2
        return reply

    with pytest.raises(github.GitHubError, match="changed while it was read"):
        github.read_previous_heads(ahead, HEAD_OID)


def test_a_pull_request_gone_on_a_later_page_raises():
    # None means "no pull request" only on the first reply; later, what was
    # read is not whole.
    from aigate import github

    pages = _Pages([], [_oid("c", i) for i in range(150)])

    def gone(variables):
        if pages.calls:
            pages.calls.append(dict(variables))
            return {"data": {"repository": {"pullRequest": None}}}
        return pages(variables)

    with pytest.raises(github.GitHubError, match="vanished"):
        github.read_previous_heads(gone, HEAD_OID)


@pytest.mark.parametrize(
    "field, value", [("baseRefName", "release"), ("baseRefOid", "d" * 40)]
)
def test_a_new_or_rewritten_base_between_pages_fails_closed(field, value):
    # A retarget or a force-push to the base changes the commit list without
    # moving the head or adding a force-push to the pull request; a list of
    # the same length would shift under the cursor.
    from aigate import github

    pages = _Pages([], [_oid("c", i) for i in range(150)])

    def retargeted(variables):
        reply = pages(variables)
        if len(pages.calls) > 1:
            reply["data"]["repository"]["pullRequest"][field] = value
        return reply

    with pytest.raises(github.GitHubError, match="base changed"):
        github.read_previous_heads(retargeted, HEAD_OID)


@pytest.mark.parametrize(
    "base, oid", [(None, "e" * 40), ("", "e" * 40), (7, "e" * 40), ("main", None)]
)
def test_an_unreadable_base_fails_closed(base, oid):
    from aigate import github

    fetch = _Pages([], [_oid("c", 1)])
    fetch.base, fetch.base_oid = base, oid
    with pytest.raises(github.GitHubError, match="base unreadable"):
        github.read_previous_heads(fetch, HEAD_OID)


@pytest.mark.parametrize("now", [None, True, "16", {}, [], "x"])
def test_an_unreadable_force_push_count_fails_closed(now):
    from aigate import github

    pages = _Pages([_oid("f", 1)], [_oid("c", 1)])

    def broken(variables):
        reply = pages(variables)
        reply["data"]["repository"]["pullRequest"]["forcedNow"] = (
            now
            if isinstance(now, list) or now == "x"
            else {"filteredCount": now} if now != {} else None
        )
        return reply

    with pytest.raises(github.GitHubError, match="force-push count"):
        github.read_previous_heads(broken, HEAD_OID)


def test_both_lists_are_paged_in_the_same_calls():
    from aigate import github

    forced = [_oid("f", i % 50) for i in range(130)]
    commits = [_oid("c", i) for i in range(120)]
    fetch = _Pages(forced, commits)
    heads = github.read_previous_heads(fetch, HEAD_OID)
    assert len(fetch.calls) == 3
    assert fetch.calls[1] == {
        "forced": True,
        "commits": True,
        "forcedBefore": "30",
        "commitsBefore": "21",  # 120 commits and the head
    }
    assert set(heads) == set(forced) | set(commits)
    # Each list's older page went in front of its newer one.
    assert heads[:2] == [forced[-1], commits[-1]]


def test_an_overlapping_second_page_of_commits_fails_closed():
    # The second page repeats commits of the first while the total adds up:
    # the commits it hides were never read.
    from aigate import github

    commits = [_oid("c", i) for i in range(150)]
    pages = _Pages([], commits)

    def overlap(variables):
        if not variables.get("commitsBefore"):
            return pages(variables)
        # 51 commits, as the count expects, but 49..99 again instead of 0..50.
        reply = pages(dict(variables, commitsBefore="100"))
        conn = reply["data"]["repository"]["pullRequest"]["commits"]
        conn["nodes"] = conn["nodes"][49:]
        conn["pageInfo"]["hasPreviousPage"] = False
        return reply

    with pytest.raises(github.GitHubError, match="twice"):
        github.read_previous_heads(overlap, HEAD_OID)


def test_a_full_page_claiming_more_without_a_cursor_fails_closed():
    from aigate import github

    pages = _Pages([_oid("f", i) for i in range(150)], [])

    def no_cursor(variables):
        reply = pages(variables)
        conn = reply["data"]["repository"]["pullRequest"].get("timelineItems")
        if conn:
            conn["pageInfo"]["startCursor"] = ""
        return reply

    with pytest.raises(github.GitHubError, match="no cursor"):
        github.read_previous_heads(no_cursor, HEAD_OID)


@pytest.mark.parametrize("key", ["timelineItems", "commits"])
def test_a_count_that_changes_between_pages_fails_closed(key):
    # A push or a rewrite while the list is read (more commits, or fewer: a
    # force-push shifts the positional cursors): the pages no longer add up.
    from aigate import github

    pages = _Pages(
        [_oid("f", i) for i in range(150)], [_oid("c", i) for i in range(150)]
    )
    count = "filteredCount" if key == "timelineItems" else "totalCount"

    def changed_later(variables):
        reply = pages(variables)
        conn = reply["data"]["repository"]["pullRequest"].get(key)
        if conn and len(pages.calls) > 1:
            conn[count] -= 10
        return reply

    with pytest.raises(github.GitHubError, match="changed while it was read"):
        github.read_previous_heads(changed_later, HEAD_OID)


def test_a_page_served_twice_fails_closed():
    from aigate import github

    pages = _Pages([_oid("f", i) for i in range(150)], [_oid("c", 0)])

    def repeated(variables):
        # The server ignores the cursor and serves the newest page again.
        return pages(dict(variables, forcedBefore=None))

    with pytest.raises(github.GitHubError, match="changed while it was read"):
        github.read_previous_heads(repeated, HEAD_OID)


def test_a_commit_listed_twice_fails_closed():
    from aigate import github

    c = _oid("c", 1)
    with pytest.raises(github.GitHubError, match="twice"):
        github.read_previous_heads(_Pages([], [c, c]), HEAD_OID)


def test_a_single_page_read_is_confirmed_too():
    # A base that moves on inside the one reply (after its baseRefOid, before
    # its commits) can drop an earlier head from the list.
    from aigate import github

    fetch = _Pages([_oid("f", 1)], [_oid("c", 1)])
    github.read_previous_heads(fetch, HEAD_OID)
    assert fetch.calls == [
        {"forced": True, "commits": True},
        {"forced": False, "commits": False},
    ]


@pytest.mark.parametrize("n", [3, 150], ids=["one page", "two pages"])
@pytest.mark.parametrize("change", ["force-push", "head", "base", "gone"])
def test_the_confirming_read_catches_a_push_during_the_last_page(change, n):
    # The last page's head and count resolved before a force-push to another
    # history that its list then showed: only the confirming read sees it.
    from aigate import github

    pages = _Pages([], [_oid("c", i) for i in range(n)])

    def pushed(variables):
        if not variables["forced"] and not variables["commits"]:
            pages.calls.append(dict(variables))
            if change == "gone":
                return {"data": {"repository": {"pullRequest": None}}}
            if change == "force-push":
                pages.lists["timelineItems"].append("d" * 40)
            elif change == "head":
                pages.head = "d" * 40
            else:
                pages.base_oid = "d" * 40
        return pages(variables)

    with pytest.raises(github.GitHubError):
        github.read_previous_heads(pushed, HEAD_OID)
    assert pages.calls[-1] == {"forced": False, "commits": False}


def test_a_commit_list_without_the_head_fails_closed():
    # Read after a force-push that headRefOid (resolved first) did not see.
    from aigate import github

    pages = _Pages([], [_oid("c", 1)])
    pages.lists["commits"].remove(HEAD_OID)
    with pytest.raises(github.GitHubError, match="do not hold the head"):
        github.read_previous_heads(pages, HEAD_OID)


def test_a_force_push_back_to_an_earlier_head_is_fine():
    # The same commit replaced twice is real history, not a repeated page.
    from aigate import github

    f = _oid("f", 1)
    assert github.read_previous_heads(_Pages([f, f], []), HEAD_OID) == [f]


@pytest.mark.parametrize(
    "node",
    [
        None,
        "x",
        {},
        {"beforeCommit": None},
        {"beforeCommit": {"oid": None}},
        {"beforeCommit": {"oid": "not-a-sha"}},
        {"commit": {"oid": "f" * 40}},
    ],
    ids=[
        "null",
        "string",
        "empty",
        "null commit",
        "null oid",
        "bad oid",
        "wrong field",
    ],
)
def test_a_node_that_names_no_commit_fails_closed(node):
    # Counted but unread, a head could hold a newer red review.
    from aigate import github

    reply = {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": HEAD_OID,
                    "baseRefName": "main",
                    "baseRefOid": "e" * 40,
                    "forcedNow": {"filteredCount": 2},
                    "timelineItems": {
                        "filteredCount": 2,
                        "pageInfo": {"hasPreviousPage": False, "startCursor": "x"},
                        "nodes": [{"beforeCommit": {"oid": "a" * 40}}, node],
                    },
                    "commits": {
                        "totalCount": 1,
                        "pageInfo": {"hasPreviousPage": False, "startCursor": "MQ"},
                        "nodes": [{"commit": {"oid": HEAD_OID}}],
                    },
                }
            }
        }
    }
    with pytest.raises(github.GitHubError, match="names no commit"):
        github.read_previous_heads(lambda variables: reply, HEAD_OID)


@pytest.mark.parametrize(
    "conn",
    [
        {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
        {"filteredCount": 1, "totalCount": 1, "nodes": []},  # no pageInfo
        {
            "filteredCount": 1,
            "totalCount": 1,
            "pageInfo": {"hasPreviousPage": True},
            "nodes": [],
        },
        {
            "filteredCount": 5,
            "totalCount": 5,
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [],
        },
        {"filteredCount": 0, "totalCount": 0, "pageInfo": {}, "nodes": []},
        {
            "filteredCount": True,
            "totalCount": True,
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [{"beforeCommit": {"oid": "a" * 40}, "commit": {"oid": "a" * 40}}],
        },
        None,
    ],
    ids=[
        "no count",
        "no page info",
        "no cursor",
        "fewer than counted",
        "no hasPreviousPage",
        "boolean count",
        "missing",
    ],
)
@pytest.mark.parametrize("key", ["timelineItems", "commits"])
def test_an_unreadable_list_of_earlier_heads_raises(key, conn):
    from aigate import github

    pull = {
        "headRefOid": HEAD_OID,
        "baseRefName": "main",
        "baseRefOid": "e" * 40,
        "forcedNow": {"filteredCount": 0},
        "timelineItems": {
            "filteredCount": 0,
            "pageInfo": {"hasPreviousPage": False, "startCursor": None},
            "nodes": [],
        },
        "commits": {
            "totalCount": 1,
            "pageInfo": {"hasPreviousPage": False, "startCursor": "MQ"},
            "nodes": [{"commit": {"oid": _oid("c", 1)}}],
        },
    }
    pull[key] = conn
    reply = {"data": {"repository": {"pullRequest": pull}}}
    with pytest.raises(github.GitHubError):
        github.read_previous_heads(lambda variables: reply, HEAD_OID)


@pytest.mark.parametrize(
    "reply",
    [{"data": {"repository": {"pullRequest": None}}}, {"data": "x"}, [], None],
)
def test_no_pull_request_in_the_reply_is_none(reply):
    from aigate import github

    assert github.read_previous_heads(lambda variables: reply, HEAD_OID) is None


def test_the_gh_call_types_each_variable(mocker):
    # Strings with -f, the number and include flags with -F, an unset cursor
    # left out (GraphQL's nullable default).
    from aigate import github

    forced = [_oid("f", i) for i in range(150)]
    pages = _Pages(forced, [HEAD_OID])
    seen = []

    def gh_json(args):
        seen.append(args)
        variables = {}
        for flag, pair in zip(args[1::2], args[2::2], strict=False):
            key, _, value = pair.partition("=")
            if key in ("forced", "commits"):
                assert flag == "-F" and value in ("true", "false")
                variables[key] = value == "true"
            elif key.endswith("Before"):
                assert flag == "-f"
                variables[key] = value
        return pages(variables)

    mocker.patch.object(github, "gh_json", side_effect=gh_json)
    heads = github.previous_heads("123/r", 7, HEAD_OID)
    assert set(heads) == set(forced)
    first, second, confirm = seen
    assert "commits=false" in confirm and "forced=false" in confirm
    assert first[3:5] == ["-f", "owner=123"] and first[7:9] == ["-F", "number=7"]
    assert not any(arg.startswith("commitsBefore=") for arg in second)
    assert second[second.index("commits=false") - 1] == "-F"
    assert second[second.index("forcedBefore=50") - 1] == "-f"


def test_a_busy_timeline_with_few_force_pushes_is_one_page():
    # A filtered timeline's totalCount counts every item (comments, labels,
    # reviews), not the force-pushes: comparing it with the page size failed
    # closed on busy pull requests with a handful of force-pushes.
    from aigate import github

    f1, f2 = _oid("f", 1), _oid("f", 2)
    reply = {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": HEAD_OID,
                    "baseRefName": "main",
                    "baseRefOid": "e" * 40,
                    "forcedNow": {"filteredCount": 2},
                    "timelineItems": {
                        "totalCount": 96,
                        "filteredCount": 2,
                        "pageInfo": {"hasPreviousPage": False, "startCursor": "x"},
                        "nodes": [{"beforeCommit": {"oid": o}} for o in (f1, f2)],
                    },
                    "commits": {
                        "totalCount": 1,
                        "pageInfo": {"hasPreviousPage": False, "startCursor": "MQ"},
                        "nodes": [{"commit": {"oid": HEAD_OID}}],
                    },
                }
            }
        }
    }
    assert github.read_previous_heads(lambda variables: reply, HEAD_OID) == [f2, f1]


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


def test_earlier_heads_past_the_time_budget_are_no_carry(monkeypatch):
    # Dozens of earlier heads, each a paginated read: the gate must still
    # finish under the approver's subprocess limit. Running out of time
    # leaves heads unread, which may hold a newer red review: no carry.
    fake = Fake()
    fake.heads = [OLD] + [f"{i:040x}" for i in range(1, 40)]
    clock = iter(float(t) for t in range(0, 1000, 5))  # 5 s per read
    # Only carry's clock: the process's own time.monotonic is left alone.
    monkeypatch.setattr(
        carry, "time", types.SimpleNamespace(monotonic=lambda: next(clock))
    )
    read = []
    signals = fake.reads().signals

    def counted(sha):
        read.append(sha)
        return signals(sha)

    reads = fake.reads()
    reads = carry.Reads(
        signals=counted,
        previous_heads=reads.previous_heads,
        run_pulls=reads.run_pulls,
        last_base_change=reads.last_base_change,
        pull_reviews=reads.pull_reviews,
    )
    got = carry.carried_review(
        reads,
        number=7,
        head=HEAD,
        opened_at=OPENED,
        required=["bugbot"],
        signals=[_run("neutral", "2026-12-03T10:00:00Z", SKIPPED)],
    )
    assert got is None
    assert len(read) <= carry.READ_BUDGET_SECONDS / 5 + 1  # stopped early


def test_a_history_read_within_the_budget_still_carries():
    assert _carry(Fake()) is not None
