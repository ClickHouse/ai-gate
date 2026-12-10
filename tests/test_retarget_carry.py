"""Tests for diff-invariant retarget carry, PR-bound Bugbot attribution, and shadow logging."""

from __future__ import annotations

import json

import pytest

from aigate import carry, cli, github
from aigate.gate import PENDING, SUCCESS, Signal

BUGBOT = "cursor"
OPENED = "2026-12-10T09:00:00Z"
REVIEWED = "2026-12-10T09:30:00Z"
MERGED = "2026-12-10T10:00:00Z"
RETARGETED = "2026-12-10T10:01:00Z"
SKIPPED = "2026-12-10T10:05:00Z"

OLD_BASE_SHA = "1" * 40
MAIN_SHA = "2" * 40
OLD_HEAD = "3" * 40
NEW_HEAD = "4" * 40

CLEAN_SUMMARY = "**Final Result:** Bugbot completed review - no issues found! ✅"
SKIP_SUMMARY = (
    "**Final Result:** Bugbot skipped this commit because no file changed "
    "since the last review."
)


def _sig(
    conclusion: str, started: str, summary: str, completed: str | None = None
) -> Signal:
    return Signal(
        app_slug=BUGBOT,
        name="Cursor Bugbot",
        conclusion=conclusion,
        started_at=started,
        completed_at=completed or started,
        summary=summary,
    )


def _file(
    name: str,
    patch: str | None,
    *,
    status: str = "modified",
    sha: str = "a" * 40,
    prev: str | None = None,
) -> dict:
    d: dict = {"filename": name, "status": status, "sha": sha}
    if patch is not None:
        d["patch"] = patch
    if prev is not None:
        d["previous_filename"] = prev
    return d


DEFAULT_DETAIL = carry.BaseChangeDetail(RETARGETED, "feat/parent", "main")


def _reads(
    *,
    detail: carry.BaseChangeDetail | None = DEFAULT_DETAIL,
    parents: list[carry.MergedParent] | None = None,
    compares: dict[tuple[str, str], tuple[str, list[dict]] | None] | None = None,
    prev_heads: list[str] | None = None,
    head_signals: dict[str, list[Signal]] | None = None,
    pull_reviews: list[tuple[str, bool]] | None = None,
    run_pulls: dict[str, list[frozenset[int]]] | None = None,
) -> carry.RetargetReads:
    if parents is None:
        parents = [carry.MergedParent(10, OLD_BASE_SHA, "main", MERGED)]
    cmp_map = compares or {}
    sigs = head_signals or {}
    rp = run_pulls or {}
    base = carry.Reads(
        signals=lambda sha: list(sigs.get(sha, [])),
        previous_heads=lambda n, h: list(prev_heads or []),
        run_pulls=lambda sha: list(rp.get(sha, [frozenset({20})])),
        last_base_change=lambda n: detail.created_at if detail else None,
        pull_reviews=lambda n: list(pull_reviews or []),
    )
    return carry.RetargetReads(
        carry=base,
        last_base_change_detail=lambda n: detail,
        merged_parent_pulls=lambda ref: list(parents),
        compare=lambda b, h: cmp_map.get((b, h)),
    )


class TestPatchesEquivalent:
    def test_line_offset_shift_after_clean_rebase_is_equivalent(self):
        p1 = "@@ -10,4 +10,5 @@ def foo():\n a\n+b\n c"
        p2 = "@@ -42,4 +45,5 @@ def foo():\n a\n+b\n c"
        ok, reason = carry.patches_equivalent(
            [_file("src/a.py", p1)], [_file("src/a.py", p2)]
        )
        assert ok and reason == "ok"

    def test_single_character_diff_is_rejected(self):
        p1 = "@@ -10,3 +10,4 @@\n a\n+b\n c"
        p2 = "@@ -10,3 +10,4 @@\n a\n+B\n c"
        ok, reason = carry.patches_equivalent(
            [_file("src/a.py", p1)], [_file("src/a.py", p2)]
        )
        assert not ok and reason == "patch-mismatch:src/a.py"

    def test_extra_file_entered_diff_is_rejected(self):
        p = "@@ -1,1 +1,2 @@\n+x"
        ok, reason = carry.patches_equivalent(
            [_file("src/a.py", p)],
            [_file("src/a.py", p), _file(".github/workflows/pwn.yml", p)],
            allow_subset=True,
        )
        assert not ok and reason == "new-files-entered-diff"

    def test_at_compare_cap_fails_closed(self):
        files = [_file(f"f{i}.py", "@@ -1 +1 @@\n+x") for i in range(300)]
        ok, reason = carry.patches_equivalent(files, files)
        assert not ok and reason == "over-compare-cap"

    def test_missing_patch_on_modified_file_fails_closed(self):
        ok, reason = carry.patches_equivalent(
            [_file("big.bin", None, status="modified")],
            [_file("big.bin", None, status="modified")],
        )
        assert not ok and reason == "missing-patch:big.bin"

    def test_added_binary_with_identical_blob_sha_matches(self):
        ok, reason = carry.patches_equivalent(
            [_file("logo.png", None, status="added", sha="f" * 40)],
            [_file("logo.png", None, status="added", sha="f" * 40)],
        )
        assert ok and reason == "ok"


class TestRetargetCarriedReview:
    def test_no_rebase_clean_ff_merge_carries(self):
        patch = "@@ -1,1 +1,2 @@\n+child line"
        reads = _reads(
            compares={
                (OLD_BASE_SHA, MAIN_SHA): ("ahead", []),
                (OLD_BASE_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
                (MAIN_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
            }
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=OLD_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert res.would_carry and res.carried is not None
        assert res.reason == "no-rebase-equivalent" and res.parent_pr == 10

    def test_no_rebase_ignores_unrelated_ci_checks_after_retarget(self):
        patch = "@@ -1,1 +1,2 @@\n+child line"
        reads = _reads(
            compares={
                (OLD_BASE_SHA, MAIN_SHA): ("ahead", []),
                (OLD_BASE_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
                (MAIN_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
            }
        )
        unrelated_ci = Signal(
            app_slug="github-actions",
            name="unit-tests",
            conclusion=SUCCESS,
            started_at=SKIPPED,
            completed_at=SKIPPED,
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=OLD_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY), unrelated_ci],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert res.would_carry and res.reason == "no-rebase-equivalent"

    def test_rebased_carry_rejects_post_retarget_review_on_prior_head(self):
        reads = _reads(
            compares={
                (OLD_BASE_SHA, OLD_HEAD): (
                    "ahead",
                    [_file("src/b.py", "@@ -1,1 +1,2 @@\n+x")],
                ),
                (MAIN_SHA, NEW_HEAD): (
                    "ahead",
                    [_file("src/b.py", "@@ -1,1 +1,2 @@\n+x")],
                ),
            },
            prev_heads=[OLD_HEAD],
            # Started AFTER RETARGETED (10:01:00Z), before SKIPPED (10:05:00Z)
            head_signals={
                OLD_HEAD: [_sig(SUCCESS, "2026-12-10T10:02:00Z", CLEAN_SUMMARY)]
            },
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=NEW_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig("neutral", SKIPPED, SKIP_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry and res.reason == "review-not-pre-retarget"

    def test_intermediate_retarget_attacker_base_is_rejected_no_rebase(self):
        # Attack: PR opened against attacker-base -> Bugbot clean at 09:30 ->
        # retargeted to feat/parent at 09:45 -> feat/parent merges at 10:00 ->
        # retargeted to main at 10:01. The 09:30 review predates the 09:45
        # intermediate base change, so it NEVER reviewed feat/parent..head.
        patch = "@@ -1,1 +1,2 @@\n+x"
        reads = _reads(
            detail=carry.BaseChangeDetail(
                RETARGETED,
                "feat/parent",
                "main",
                previous_change_at="2026-12-10T09:45:00Z",
            ),
            compares={
                (OLD_BASE_SHA, MAIN_SHA): ("ahead", []),
                (OLD_BASE_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
                (MAIN_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
            },
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=OLD_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry
        assert res.reason == "review-predates-previous-base-change"

    def test_intermediate_retarget_attacker_base_is_rejected_rebased(self):
        patch = "@@ -1,1 +1,2 @@\n+x"
        reads = _reads(
            detail=carry.BaseChangeDetail(
                RETARGETED,
                "feat/parent",
                "main",
                previous_change_at="2026-12-10T09:45:00Z",
            ),
            compares={
                (OLD_BASE_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", patch)]),
                (MAIN_SHA, NEW_HEAD): ("ahead", [_file("src/b.py", patch)]),
            },
            prev_heads=[OLD_HEAD],
            head_signals={OLD_HEAD: [_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)]},
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=NEW_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig("neutral", SKIPPED, SKIP_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry
        assert res.reason == "review-predates-previous-base-change"

    def test_last_base_change_detail_records_previous_change_and_fails_closed_on_truncation(
        self, mocker
    ):
        mocker.patch.object(
            github,
            "gh_json",
            return_value={
                "data": {
                    "repository": {
                        "pullRequest": {
                            "timelineItems": {
                                "pageInfo": {"hasPreviousPage": False},
                                "nodes": [
                                    {
                                        "__typename": "BaseRefChangedEvent",
                                        "createdAt": "2026-12-10T09:45:00Z",
                                        "previousRefName": "attacker-base",
                                        "currentRefName": "feat/parent",
                                    },
                                    {
                                        "__typename": "AutomaticBaseChangeSucceededEvent",
                                        "createdAt": RETARGETED,
                                        "oldBase": "feat/parent",
                                        "newBase": "main",
                                    },
                                ],
                            }
                        }
                    }
                }
            },
        )
        got = github.last_base_change_detail("o/r", 20)
        assert got == carry.BaseChangeDetail(
            RETARGETED,
            "feat/parent",
            "main",
            previous_change_at="2026-12-10T09:45:00Z",
        )

        # Truncated timeline fails closed.
        mocker.patch.object(
            github,
            "gh_json",
            return_value={
                "data": {
                    "repository": {
                        "pullRequest": {
                            "timelineItems": {
                                "pageInfo": {"hasPreviousPage": True},
                                "nodes": [],
                            }
                        }
                    }
                }
            },
        )
        assert github.last_base_change_detail("o/r", 20) is None

        # Null / non-dict timeline nodes (GraphQL gaps) fail closed.
        mocker.patch.object(
            github,
            "gh_json",
            return_value={
                "data": {
                    "repository": {
                        "pullRequest": {
                            "timelineItems": {
                                "pageInfo": {"hasPreviousPage": False},
                                "nodes": [
                                    None,
                                    {
                                        "__typename": "BaseRefChangedEvent",
                                        "createdAt": RETARGETED,
                                        "previousRefName": "feat/parent",
                                        "currentRefName": "main",
                                    },
                                ],
                            }
                        }
                    }
                }
            },
        )
        assert github.last_base_change_detail("o/r", 20) is None

    def test_merged_parent_pulls_bounds_single_page_and_fails_closed_on_cap_or_malformed(
        self, mocker
    ):
        from aigate import github

        called_args: list[list[str]] = []

        def fake_gh(args):
            called_args.append(list(args))
            return [
                {
                    "number": 10,
                    "merged_at": MERGED,
                    "head": {"sha": OLD_BASE_SHA},
                    "base": {"ref": "main"},
                },
                {
                    "number": 11,
                    "merged_at": MERGED,
                    "head": {"sha": "f" * 40},
                    "base": {"ref": "main"},
                },
                {"number": 12, "merged_at": None},
            ]

        mocker.patch.object(github, "gh_json", side_effect=fake_gh)
        got = github.merged_parent_pulls("o/r", "feat/parent")
        assert len(got) == 2
        assert {p.number for p in got} == {10, 11}
        assert "--paginate" not in called_args[0]
        assert "per_page=100" in called_args[0][0]

        full_page = [
            {
                "number": i,
                "merged_at": MERGED,
                "head": {"sha": OLD_BASE_SHA},
                "base": {"ref": "main"},
            }
            for i in range(100)
        ]
        mocker.patch.object(github, "gh_json", return_value=full_page)
        with pytest.raises(github.GitHubError):
            github.merged_parent_pulls("o/r", "feat/parent")

        mocker.patch.object(github, "gh_json", return_value=[{"merged_at": MERGED}])
        with pytest.raises(github.GitHubError):
            github.merged_parent_pulls("o/r", "feat/parent")

    def test_squash_merge_plus_clean_rebase_with_skip_carries(self):
        p_old = "@@ -5,2 +5,3 @@\n x\n+child"
        p_new = "@@ -25,2 +25,3 @@\n x\n+child"
        reads = _reads(
            compares={
                (OLD_BASE_SHA, OLD_HEAD): ("ahead", [_file("src/b.py", p_old)]),
                (MAIN_SHA, NEW_HEAD): ("ahead", [_file("src/b.py", p_new)]),
            },
            prev_heads=[OLD_HEAD],
            head_signals={OLD_HEAD: [_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)]},
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=NEW_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig("neutral", SKIPPED, SKIP_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert res.would_carry and res.carried is not None
        assert res.reason == "rebased-patch-equivalent"
        assert res.from_head == OLD_HEAD

    def test_unmerged_parent_retarget_is_refused(self):
        reads = _reads(parents=[])
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=OLD_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry and res.reason == "parent-not-merged"

    def test_ambiguous_reused_parent_branch_is_refused(self):
        reads = _reads(
            parents=[
                carry.MergedParent(10, OLD_BASE_SHA, "main", MERGED),
                carry.MergedParent(11, "9" * 40, "main", "2026-12-10T09:50:00Z"),
            ]
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=OLD_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry and res.reason == "ambiguous-parent-branch"

    def test_smuggled_extra_line_during_rebase_is_refused(self):
        reads = _reads(
            compares={
                (OLD_BASE_SHA, OLD_HEAD): (
                    "ahead",
                    [_file("src/b.py", "@@ -1,1 +1,2 @@\n+child")],
                ),
                (MAIN_SHA, NEW_HEAD): (
                    "ahead",
                    [_file("src/b.py", "@@ -1,1 +1,3 @@\n+child\n+backdoor()")],
                ),
            },
            prev_heads=[OLD_HEAD],
            head_signals={OLD_HEAD: [_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)]},
        )
        res = carry.retarget_carried_review(
            reads,
            number=20,
            head=NEW_HEAD,
            opened_at=OPENED,
            required=["bugbot"],
            signals=[_sig("neutral", SKIPPED, SKIP_SUMMARY)],
            current_base_ref="main",
            current_base_sha=MAIN_SHA,
        )
        assert not res.would_carry and res.reason == "patch-mismatch:src/b.py"


class TestPrBoundBugbotAttribution:
    def test_clean_cursor_bot_review_on_head_after_cutoff_matches(self, mocker):
        mocker.patch.object(
            github,
            "pull_reviews",
            return_value=[
                {
                    "user": {"login": "cursor[bot]"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\n✅ {github.BUGBOT_CLEAN_REVIEW}!",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T10:10:00Z",
                }
            ],
        )
        assert github.bugbot_clean_review_on_head("o/r", 20, NEW_HEAD, RETARGETED)

    def test_forged_stale_or_pre_cutoff_reviews_do_not_match(self, mocker):
        mocker.patch.object(
            github,
            "pull_reviews",
            return_value=[
                {
                    "user": {"login": "attacker"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\n{github.BUGBOT_CLEAN_REVIEW}",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T10:10:00Z",
                },
                {
                    "user": {"login": "cursor[bot]"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\n<!-- BUGBOT_REVIEW_STALE -->\n{github.BUGBOT_CLEAN_REVIEW}",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T10:10:00Z",
                },
                {
                    "user": {"login": "cursor[bot]"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\n{github.BUGBOT_CLEAN_REVIEW}",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T09:59:00Z",
                },
            ],
        )
        assert not github.bugbot_clean_review_on_head("o/r", 20, NEW_HEAD, RETARGETED)

    def test_later_findings_review_vetoes_earlier_clean_review_on_head(self, mocker):
        mocker.patch.object(
            github,
            "pull_reviews",
            return_value=[
                {
                    "user": {"login": "cursor[bot]"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\n✅ {github.BUGBOT_CLEAN_REVIEW}!",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T10:10:00Z",
                },
                {
                    "user": {"login": "cursor[bot]"},
                    "body": f"{github.BUGBOT_REVIEW_MARK}\nCursor Bugbot found 1 potential issue.",
                    "commit_id": NEW_HEAD,
                    "submitted_at": "2026-12-10T10:15:00Z",
                },
            ],
        )
        assert not github.bugbot_clean_review_on_head("o/r", 20, NEW_HEAD, RETARGETED)


class TestShadowLoggingDoesNotAlterVerdict:
    def test_retarget_carry_shadow_logs_but_keeps_pending(
        self, mocker, monkeypatch, capsys
    ):
        monkeypatch.setenv("AIGATE_RETARGET_CARRY_SHADOW", "true")
        mocker.patch.object(github, "read_config_text", return_value=None)
        mocker.patch.object(
            github,
            "review_signals",
            return_value=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
        )
        mocker.patch.object(github, "last_base_change", return_value=RETARGETED)
        mocker.patch.object(
            github,
            "retarget_reads",
            return_value=_reads(
                compares={
                    (OLD_BASE_SHA, MAIN_SHA): ("ahead", []),
                    (OLD_BASE_SHA, OLD_HEAD): (
                        "ahead",
                        [_file("src/b.py", "@@ -1,1 +1,2 @@\n+x")],
                    ),
                    (MAIN_SHA, OLD_HEAD): (
                        "ahead",
                        [_file("src/b.py", "@@ -1,1 +1,2 @@\n+x")],
                    ),
                }
            ),
        )
        pull = github.PullRef(20, OLD_HEAD, "main", OPENED, diff_base_sha=MAIN_SHA)
        decision = cli.evaluate("o/r", pull, "cursor[bot]", human_fallback=False)
        # Shadow mode NEVER turns PENDING into SUCCESS.
        assert decision.outcome == PENDING
        lines = [
            json.loads(line)
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("{")
        ]
        shadow = [r for r in lines if r.get("event") == "retarget-carry-shadow"]
        assert len(shadow) == 1
        assert shadow[0]["would_carry"] is True
        assert shadow[0]["reason"] == "no-rebase-equivalent"

    def test_pr_review_attribution_shadow_logs_and_still_runs_sole_pull(
        self, mocker, monkeypatch, capsys
    ):
        monkeypatch.setenv("AIGATE_PR_REVIEW_ATTRIBUTION_SHADOW", "true")
        mocker.patch.object(github, "read_config_text", return_value=None)
        mocker.patch.object(
            github,
            "review_signals",
            return_value=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)],
        )
        mocker.patch.object(
            github, "signals_for", return_value=[_sig(SUCCESS, REVIEWED, CLEAN_SUMMARY)]
        )
        mocker.patch.object(github, "last_base_change", return_value=None)
        mocker.patch.object(github, "bugbot_clean_review_on_head", return_value=True)
        sole = mocker.patch.object(github, "other_pulls_containing", return_value=[99])
        mocker.patch.object(
            github, "shared_commit_reasons", return_value={99: github.CONTAINS}
        )
        pull = github.PullRef(20, OLD_HEAD, "main", OPENED)
        decision = cli.evaluate("o/r", pull, "cursor[bot]", human_fallback=False)
        # Shadow mode still runs _sole_pull and keeps FAILURE.
        sole.assert_called_once()
        assert decision.outcome == "failure"
        lines = [
            json.loads(line)
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("{")
        ]
        shadow = [r for r in lines if r.get("event") == "pr-review-attribution-shadow"]
        assert len(shadow) == 1 and shadow[0]["would_attribute"] is True
