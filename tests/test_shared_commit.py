"""``other_pulls_containing``: which other pull requests a head commit is part of.

A pull request was refused (2026-11-25) as "also part of" another one that
is stacked ON TOP of it: GitHub's ``commits/{sha}/pulls``
also lists a pull request whose base branch ends at the commit. Only one that
contains the commit (as its head, or in its own commit list) counts.
"""

from __future__ import annotations

import pytest

from aigate import github

# conftest.py stubs it for every test; these test the real one.
other_pulls_containing = github.other_pulls_containing
SLUG = "o/r"
SHA = "c" * 40


def _pr(number: int, head: str, base_sha: str = "0" * 40) -> dict:
    return {"number": number, "head": {"sha": head}, "base": {"sha": base_sha}}


@pytest.fixture(autouse=True)
def _no_cache():
    github._shared_commit_cache.clear()
    github._shared_commit_reasons.clear()
    yield
    github._shared_commit_cache.clear()
    github._shared_commit_reasons.clear()


def _wire(
    mocker,
    associated: list,
    hits: list,
    commits: dict,
    *,
    total_count: int | None = None,
    incomplete: bool = False,
):
    def gh_json(args):
        if args[0].endswith("/pulls") and "commits/" in args[0]:
            return associated
        if args[0] == "search/issues":
            return {
                "items": [{"number": n} for n in hits],
                "total_count": len(hits) if total_count is None else total_count,
                "incomplete_results": incomplete,
            }
        raise AssertionError(args)

    mocker.patch.object(github, "gh_json", side_effect=gh_json)
    mocker.patch.object(
        github,
        "_gh_list",
        side_effect=lambda path: [
            {"sha": s} for s in commits[int(path.split("/pulls/")[1].split("/")[0])]
        ],
    )


def test_a_pr_stacked_on_top_is_not_counted(mocker):
    # The stacked pull request's base branch ends at SHA; its own commits do not include it.
    _wire(
        mocker,
        associated=[_pr(20804, SHA), _pr(20794, "d" * 40, base_sha=SHA)],
        hits=[20804],
        commits={20794: ["d" * 40, "e" * 40]},
    )
    assert other_pulls_containing(SLUG, SHA, 20804) == []


def test_stack_child_matching_head_ref_skips_commit_lookup(mocker):
    child = {
        "number": 20794,
        "head": {"sha": "d" * 40, "ref": "feat-child"},
        "base": {"sha": SHA, "ref": "feat-parent"},
    }
    _wire(
        mocker,
        associated=[_pr(20804, SHA), child],
        hits=[20804],
        commits={},
    )
    assert other_pulls_containing(SLUG, SHA, 20804, head_ref="feat-parent") == []
    assert github._gh_list.call_count == 0


def test_matching_base_ref_with_different_base_sha_is_still_checked(mocker):
    # Cross-repo ref collision or a PR whose base moved past SHA: base.sha != SHA
    # must NOT skip the pulls/{n}/commits lookup.
    other = {
        "number": 20795,
        "head": {"sha": "d" * 40, "ref": "other-branch"},
        "base": {"sha": "0" * 40, "ref": "feat-parent"},
    }
    _wire(
        mocker,
        associated=[_pr(20804, SHA), other],
        hits=[20804],
        commits={20795: [SHA, "d" * 40]},
    )
    assert other_pulls_containing(SLUG, SHA, 20804, head_ref="feat-parent") == [20795]
    assert github._gh_list.call_count == 1


def test_search_hits_created_after_review_started_are_skipped(mocker):
    # 50 later PRs (e.g. stacked PRs or stack-summary comments mentioning SHA)
    # opened after the clean review started could never have triggered it and
    # must not burn the 40-lookup budget.
    later = [{"number": n, "created_at": "2026-12-10T11:00:00Z"} for n in range(1, 51)]
    decoy = {"number": 99, "created_at": "2026-12-10T09:50:00Z"}
    items = [{"number": 20804, "created_at": "2026-12-10T09:00:00Z"}, *later, decoy]

    def gh_json(args):
        if args[0].endswith("/pulls") and "commits/" in args[0]:
            return [_pr(20804, SHA)]
        if args[0] == "search/issues":
            return {
                "items": items,
                "total_count": len(items),
                "incomplete_results": False,
            }
        raise AssertionError(args)

    mocker.patch.object(github, "gh_json", side_effect=gh_json)
    mocker.patch.object(
        github,
        "_gh_list",
        side_effect=lambda path: [{"sha": SHA}] if "/pulls/99/" in path else [],
    )
    # Decoy #99 opened before the review started IS checked and caught; the 50
    # later PRs are skipped with zero commit-list lookups.
    assert other_pulls_containing(
        SLUG, SHA, 20804, run_started_at="2026-12-10T10:00:00Z"
    ) == [99]
    assert github._gh_list.call_count == 1


def test_another_pr_with_the_same_head_is_counted(mocker):
    _wire(
        mocker,
        associated=[_pr(20804, SHA), _pr(30000, SHA)],
        hits=[20804],
        commits={},
    )
    assert other_pulls_containing(SLUG, SHA, 20804) == [30000]
    assert github.shared_commit_reasons(SLUG, SHA, 20804) == {30000: github.SAME_HEAD}


def test_mentions_that_do_not_contain_the_commit_are_not_the_cap(mocker):
    # nerve-private #730 and #757: 22 other pull requests mention the SHA in
    # text. Only this pull request contains it. The cap counts containers,
    # after their commit lists are read.
    others = list(range(1, 23))
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804, *others],
        commits={n: ["a" * 40] for n in others},
    )
    assert other_pulls_containing(SLUG, SHA, 20804) == []
    assert github._gh_list.call_count == 22


def test_exactly_the_cap_of_pull_requests_that_contain_the_commit_is_reported(mocker):
    others = list(range(1, 21))
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804, *others],
        commits={n: [SHA] for n in others},
    )
    assert other_pulls_containing(SLUG, SHA, 20804) == others


def test_more_pull_requests_that_contain_the_commit_than_the_cap_raises(mocker):
    others = list(range(1, 22))
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804, *others],
        commits={n: [SHA] for n in others},
    )
    with pytest.raises(github.GitHubRefusalError, match="more than 20"):
        other_pulls_containing(SLUG, SHA, 20804)
    assert github._gh_list.call_count == 21


def test_a_complete_search_past_one_page_is_a_refusal(mocker):
    # More hits than the one page of 100 do not shrink on a retry. Unseen
    # hits may contain the commit, so this is a withhold, not a dead-letter retry.
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804],
        commits={},
        total_count=101,
    )
    with pytest.raises(github.GitHubRefusalError, match="more than one page"):
        other_pulls_containing(SLUG, SHA, 20804)
    assert github._gh_list.call_count == 0


def test_an_incomplete_search_stays_a_retry(mocker):
    # incomplete_results means the search timed out. A retry can finish it,
    # even when the partial total is already past one page.
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804],
        commits={},
        total_count=500,
        incomplete=True,
    )
    with pytest.raises(github.GitHubError, match="incomplete results") as info:
        other_pulls_containing(SLUG, SHA, 20804)
    assert not isinstance(info.value, github.GitHubRefusalError)


def test_a_mention_list_past_the_lookup_budget_is_not_finished(mocker, monkeypatch):
    monkeypatch.setattr(github, "_MAX_SHARED_HEAD_LOOKUPS", 3)
    others = [1, 2, 3, 4]
    _wire(
        mocker,
        associated=[_pr(20804, SHA)],
        hits=[20804, *others],
        commits={n: ["a" * 40] for n in others},
    )
    with pytest.raises(github.GitHubRefusalError, match="without finishing"):
        other_pulls_containing(SLUG, SHA, 20804)
    assert github._gh_list.call_count == 3


def test_a_pr_that_once_had_the_commit_as_head_is_counted(mocker):
    # Pushed past since: the commit is still in its commit list.
    _wire(
        mocker,
        associated=[_pr(20804, SHA), _pr(30001, "f" * 40)],
        hits=[20804],
        commits={30001: [SHA, "f" * 40]},
    )
    assert other_pulls_containing(SLUG, SHA, 20804) == [30001]
    assert github.shared_commit_reasons(SLUG, SHA, 20804) == {30001: github.CONTAINS}


class TestTheMessage:
    def _summary(self, others, reasons):
        from aigate import cli

        return cli._shared_commit_summary(others, reasons)

    def test_a_same_head_duplicate_says_so_and_asks_for_a_new_commit(self):
        text = self._summary([30000], {30000: github.SAME_HEAD})
        assert "#30000 has this exact commit as head" in text
        assert "Push a new commit here" in text
        assert "closing #30000 alone does not clear this check" in text

    def test_a_pushed_past_pr_asks_for_a_new_commit_not_a_close(self):
        text = self._summary([30001], {30001: github.CONTAINS})
        assert "it was its head at some point" in text
        assert "close" not in text.split("**What to do:**")[1].split("Or ask")[0]

    def test_every_message_says_a_stack_needs_nothing_closed(self):
        for reasons in ({1: github.SAME_HEAD}, {1: github.CONTAINS}, {}):
            assert "nothing needs closing for a stack" in self._summary([1], reasons)

    def test_without_reasons_it_still_names_the_prs(self):
        assert "also part of #7" in self._summary([7], {})
