from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
import yaml

from aigate import cli, github
from aigate.gate import FAILURE, PENDING, SUCCESS, Decision, Signal
from aigate.reviewers import REVIEWERS

# When every test pull request was opened: before any reviewer run.
OPENED = "2000-01-01T00:00:00Z"

BUGBOT = REVIEWERS["bugbot"].app_slug


def test_resolve_pull_from_pull_request_event():
    event = {
        "pull_request": {
            "number": 7,
            "head": {"sha": "abc"},
            "base": {"ref": "main"},
            "created_at": OPENED,
        }
    }
    pr = github.resolve_pull(event, "o/r")
    assert (pr.number, pr.head_sha, pr.base_ref) == (7, "abc", "main")


def test_resolve_pull_from_check_run_event_with_pr_attached(mocker):
    pulls = {
        "repos/o/r/pulls/9": {
            "number": 9,
            "head": {"sha": "def"},
            "base": {"ref": "release/1"},
        }
    }
    mocker.patch.object(github, "gh_json", side_effect=lambda a: pulls[a[0]])
    event = {
        "check_run": {
            "head_sha": "def",
            "pull_requests": [
                {"number": 9, "head": {"sha": "def"}, "base": {"ref": "release/1"}}
            ],
        }
    }
    pr = github.resolve_pull(event, "o/r")
    assert (pr.number, pr.head_sha, pr.base_ref) == (9, "def", "release/1")


def test_resolve_pull_from_a_check_run_reads_where_a_stacked_pr_lands(mocker):
    # A check run's pull request entry is abbreviated: no stack in it.
    pulls = {
        "repos/o/r/pulls/9": {
            "number": 9,
            "head": {"sha": "def"},
            "base": {"ref": "lower"},
            "stack": {"base": {"ref": "main"}},
        }
    }
    mocker.patch.object(github, "gh_json", side_effect=lambda a: pulls[a[0]])
    event = {
        "check_run": {
            "head_sha": "def",
            "pull_requests": [
                {"number": 9, "head": {"sha": "def"}, "base": {"ref": "lower"}}
            ],
        }
    }
    pr = github.resolve_pull(event, "o/r")
    assert (pr.number, pr.head_sha, pr.base_ref) == (9, "def", "main")


def test_resolve_pull_from_status_event_looks_up_by_sha(mocker):
    mocker.patch.object(
        github,
        "gh_json",
        return_value=[
            {
                "number": 11,
                "head": {"sha": "f00"},
                "base": {"ref": "main"},
                "created_at": OPENED,
            }
        ],
    )
    pr = github.resolve_pull({"sha": "f00"}, "o/r")
    assert pr.number == 11


def test_resolve_pull_raises_when_nothing_matches():
    with pytest.raises(github.GitHubError):
        github.resolve_pull({}, "o/r")


def test_read_config_text_returns_none_on_404(mocker):
    proc = mocker.Mock(returncode=1, stdout="", stderr="HTTP 404: Not Found")
    mocker.patch.object(github.subprocess, "run", return_value=proc)
    assert github.read_config_text("o/r", "main", ".github/ai-gate.yml") is None


def test_read_config_text_decodes_and_reads_from_base_ref(mocker):
    body = base64.b64encode(b"reviewers:\n  - bugbot\n").decode()
    proc = mocker.Mock(returncode=0, stdout=f'{{"content":"{body}"}}', stderr="")
    run = mocker.patch.object(github.subprocess, "run", return_value=proc)
    text = github.read_config_text("o/r", "trunk", ".github/ai-gate.yml")
    assert text is not None and "bugbot" in text
    argv = run.call_args.args[0]
    # Must have asked for the base ref, never the PR head.
    assert "ref=trunk" in argv
    # Must force GET: without --method GET, `gh api -f` POSTs, the contents
    # endpoint 404s, and the gate silently treats every config file as absent.
    assert argv[argv.index("--method") + 1] == "GET"


def _patch_event(mocker, slug="o/r", base="main", head="abc", head_repo=None):
    # The head's repository: this one unless a test says a fork's.
    head_repo = head_repo or slug
    mocker.patch.object(github, "repo_slug", return_value=slug)
    mocker.patch.object(
        github,
        "read_event",
        return_value={
            "pull_request": {
                "number": 1,
                "head": {"sha": head, "repo": {"full_name": head_repo}},
                "base": {"ref": base},
                "created_at": OPENED,
            }
        },
    )
    # One pull request on this head SHA, so the same-head fold is a no-op.
    mocker.patch.object(
        github,
        "open_pull_refs_for_sha",
        return_value=[github.PullRef(1, head, base, OPENED)],
    )
    # A red gate lists the reviewer's unresolved findings; none by default.
    mocker.patch.object(github, "review_threads", return_value={})
    # The live PR (re-runs replay the original event): same head, not a draft.
    mocker.patch.object(
        github,
        "pull_detail",
        return_value={
            "head": {"sha": head, "repo": {"full_name": head_repo}},
            "draft": False,
        },
    )
    # Stub the PR comment I/O. No existing comment by default, and no actor
    # login (the github.token / App-token case).
    mocker.patch.object(github, "list_issue_comments", return_value=[])
    mocker.patch.object(github, "create_issue_comment")
    mocker.patch.object(github, "update_issue_comment")
    mocker.patch.object(github, "current_actor_login", return_value=None)
    # No reviews by default, so the human fallback applies only when a test
    # sets one up.
    mocker.patch.object(github, "pull_reviews", return_value=[])
    mocker.patch.object(github, "pull_author", return_value="author")
    mocker.patch.object(github, "repo_role", return_value="write")
    # Return the check-run stub so a test can assert what was posted.
    return mocker.patch.object(github, "post_check_run")


def test_cmd_gate_green_when_bugbot_clean(mocker):
    _patch_event(mocker)
    mocker.patch.object(
        github, "read_config_text", return_value=None
    )  # default: bugbot
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    assert cli.main(["gate"]) == 0


def test_cmd_gate_red_on_forged_check(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug="github-actions", name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    assert cli.main(["gate"]) == 1


def test_cmd_gate_fails_closed_on_bad_config(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value="reviewers: []\n")
    # signals_for should not even matter; config error fails closed.
    assert cli.main(["gate"]) == 1
    # Even a config error posts a red gate check, not just a failed job.
    assert post.called
    assert post.call_args.args[3] == "completed" and post.call_args.args[4] == "failure"


def test_cmd_gate_posts_green_check_on_clean_review(mocker):
    # A clean review posts a completed/success gate check on the head SHA.
    post = _patch_event(mocker, head="deadbeef")
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    assert cli.main(["gate"]) == 0
    assert post.called
    _slug, head_sha, name, status, conclusion = post.call_args.args[:5]
    assert name == cli.CHECK_RUN_NAME
    assert head_sha == "deadbeef"
    assert status == "completed" and conclusion == "success"


def test_cmd_gate_posts_in_progress_check_when_waiting(mocker):
    # No review yet -> PENDING -> in_progress with no conclusion.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[3] == "in_progress" and post.call_args.args[4] is None


def test_cmd_gate_comments_why_a_human_is_required(mocker):
    # A blocked PR explains why on the conversation, not only in a check.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])  # PENDING -> red
    create = github.create_issue_comment
    assert cli.main(["gate"]) == 1
    assert create.called
    slug, number, body = create.call_args.args
    assert (slug, number) == ("o/r", 1)
    assert cli.GATE_COMMENT_MARKER in body
    assert "Waiting for AI review" in body


def test_cmd_gate_skips_comment_on_a_clean_pass_never_blocked(mocker):
    # A PR that was never blocked gets no comment.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    assert cli.main(["gate"]) == 0
    assert not github.create_issue_comment.called
    assert not github.update_issue_comment.called


def test_cmd_gate_edits_the_existing_comment_in_place_once_green(mocker):
    # Once the gate clears, the existing comment is edited, not duplicated.
    _patch_event(mocker)
    mocker.patch.object(
        github,
        "list_issue_comments",
        return_value=[
            {
                "id": 555,
                "body": f"{cli.GATE_COMMENT_MARKER}\nold reason",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
            }
        ],
    )
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    assert cli.main(["gate"]) == 0
    assert not github.create_issue_comment.called
    update = github.update_issue_comment
    assert update.called
    _slug, comment_id, body = update.call_args.args
    assert comment_id == 555
    assert cli.GATE_COMMENT_MARKER in body


def test_cmd_gate_ignores_a_human_planted_marker_comment(mocker):
    # A user comment containing the marker is not the gate's comment, or an
    # author could plant one and hijack which comment gets edited.
    _patch_event(mocker)
    mocker.patch.object(
        github,
        "list_issue_comments",
        return_value=[
            {
                "id": 999,
                "body": f"{cli.GATE_COMMENT_MARKER}\nplanted by the PR author",
                "user": {"login": "some-author", "type": "User"},
            }
        ],
    )
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])  # PENDING -> red
    assert cli.main(["gate"]) == 1
    assert not github.update_issue_comment.called
    assert github.create_issue_comment.called


def test_cmd_gate_matches_its_own_comment_when_run_with_a_pat(mocker):
    # A PAT posts as a User, not a Bot; its comment is still matched by login.
    _patch_event(mocker)
    mocker.patch.object(github, "current_actor_login", return_value="aigate-bot-pat")
    mocker.patch.object(
        github,
        "list_issue_comments",
        return_value=[
            {
                "id": 777,
                "body": f"{cli.GATE_COMMENT_MARKER}\nold reason",
                "user": {"login": "aigate-bot-pat", "type": "User"},
            }
        ],
    )
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])  # PENDING -> red
    assert cli.main(["gate"]) == 1
    assert not github.create_issue_comment.called
    update = github.update_issue_comment
    assert update.called
    _slug, comment_id, _body = update.call_args.args
    assert comment_id == 777


def test_cmd_gate_falls_back_to_create_when_the_update_fails(mocker):
    # If the existing comment cannot be edited (e.g. it was deleted), post a
    # new one rather than drop the reason.
    _patch_event(mocker)
    mocker.patch.object(
        github,
        "list_issue_comments",
        return_value=[
            {
                "id": 555,
                "body": f"{cli.GATE_COMMENT_MARKER}\nold reason",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
            }
        ],
    )
    mocker.patch.object(
        github, "update_issue_comment", side_effect=github.GitHubError("404")
    )
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])  # PENDING -> red
    assert cli.main(["gate"]) == 1
    assert github.update_issue_comment.called
    assert github.create_issue_comment.called


# The action sits at the root of the standalone repository, or under
# .github/actions/ai-gate/ where the package is vendored into a larger one.
_ROOT = Path(__file__).resolve().parents[1]
# The release the org-required workflow currently pins (not the package
# version, which may be ahead until that tag exists).

ACTION = next(
    p
    for p in (
        _ROOT / "action.yml",
        _ROOT.parents[2] / ".github/actions/ai-gate/action.yml",
    )
    if p.exists()
)


def test_action_mode_defaults_to_enforce_and_is_never_interpolated_into_shell():
    action = yaml.safe_load(ACTION.read_text())
    assert action["inputs"]["mode"]["default"] == "enforce"
    step = next(
        s for s in action["runs"]["steps"] if s.get("name") == "Evaluate the gate"
    )
    # The input reaches the script only through env: `${{ inputs.mode }}` inside
    # `run:` would let a caller-supplied value inject shell.
    assert "inputs.mode" not in step["run"]
    assert step["env"]["AIGATE_MODE"] == "${{ inputs.mode }}"
    # wait-seconds likewise goes through env, and defaults to "0" (no wait).
    assert action["inputs"]["wait-seconds"]["default"] == "0"
    assert "inputs.wait-seconds" not in step["run"]
    assert step["env"]["AIGATE_WAIT_SECONDS"] == "${{ inputs.wait-seconds }}"
    # post-check-run likewise, defaulting to posting (the advisory callers
    # need the check-run; the org-required workflow turns it off).
    assert action["inputs"]["post-check-run"]["default"] == "true"
    assert "inputs.post-check-run" not in step["run"]
    assert step["env"]["AIGATE_POST_CHECK_RUN"] == "${{ inputs.post-check-run }}"
    # Only the two known modes run the gate; anything else fails the step.
    assert "enforce) exec python -P -m aigate gate ;;" in step["run"]
    assert "shadow)  exec python -P -m aigate gate --shadow ;;" in step["run"]
    assert "exit 1" in step["run"]


def test_gate_folds_across_same_head_prs_and_takes_the_strictest(mocker):
    # Two open PRs share a head: one into main (red), one into a weak base
    # (green). The check is per commit, so the strictest verdict must win.
    from aigate.gate import Decision

    post = _patch_event(mocker, head="c0ffee")
    mocker.patch.object(
        github,
        "open_pull_refs_for_sha",
        return_value=[
            github.PullRef(1, "c0ffee", "main", OPENED),
            github.PullRef(2, "c0ffee", "attacker-base", OPENED),
        ],
    )

    def fake_eval(slug, pull, reviewer_login):
        if pull.base_ref == "main":
            return Decision(
                outcome="failure", title="red", summary="main not satisfied"
            )
        return Decision(outcome=SUCCESS, title="green", summary="weak base green")

    mocker.patch.object(cli, "evaluate", side_effect=fake_eval)
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[3] == "completed" and post.call_args.args[4] == "failure"
    # The posted summary says it was judged across more than one PR.
    assert "across 2 open pull requests" in post.call_args.args[6]


def test_gate_is_green_only_when_every_same_head_pr_is_green(mocker):
    from aigate.gate import Decision

    post = _patch_event(mocker, head="c0ffee")
    mocker.patch.object(
        github,
        "open_pull_refs_for_sha",
        return_value=[
            github.PullRef(1, "c0ffee", "main", OPENED),
            github.PullRef(2, "c0ffee", "release/1", OPENED),
        ],
    )
    mocker.patch.object(
        cli,
        "evaluate",
        side_effect=lambda *a, **k: Decision(outcome=SUCCESS, title="ok", summary="ok"),
    )
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_changed_paths_includes_rename_sources(mocker):
    # Both paths of a rename count, so renaming a sensitive file does not dodge
    # the risk tier.
    page = [
        {"filename": "utils/helper.py"},
        {"filename": "src/new.py", "previous_filename": "src/auth/token.py"},
    ]
    mocker.patch.object(github, "gh_json", return_value=[page])
    paths = github.changed_paths("o/r", 7)
    assert "src/auth/token.py" in paths
    assert "src/new.py" in paths


# --- in-run wait: a ruleset-required workflow is not re-triggered when the
# reviewer finishes, so the gate waits within the run.


def _pending(title="waiting"):
    return Decision(outcome=PENDING, title=title, summary="reviewer in progress")


def _success(title="clean"):
    return Decision(outcome=SUCCESS, title=title, summary="reviewer passed")


def test_gate_waits_then_greens_when_reviewer_lands(mocker):
    _patch_event(mocker)
    mocker.patch.dict(
        "os.environ", {"AIGATE_WAIT_SECONDS": "40", "AIGATE_POLL_SECONDS": "20"}
    )
    sleep = mocker.patch.object(cli.time, "sleep")
    # First evaluation is PENDING (Bugbot not done); it concludes on the next poll.
    ev = mocker.patch.object(
        cli, "_evaluate_head", side_effect=[_pending(), _success()]
    )
    assert cli.main(["gate"]) == 0
    assert sleep.call_count == 1  # one poll was enough
    assert ev.call_count == 2  # initial + one re-evaluation


def test_gate_wait_times_out_stays_red_with_bounded_polls(mocker):
    _patch_event(mocker)
    mocker.patch.dict(
        "os.environ", {"AIGATE_WAIT_SECONDS": "40", "AIGATE_POLL_SECONDS": "20"}
    )
    sleep = mocker.patch.object(cli.time, "sleep")
    # Reviewer never finishes within the window -> fail closed (red), never hang.
    ev = mocker.patch.object(cli, "_evaluate_head", return_value=_pending())
    assert cli.main(["gate"]) == 1
    assert sleep.call_count == 2  # 40s / 20s poll = exactly two naps, then stop
    assert ev.call_count == 3  # initial + two re-evaluations


def test_gate_without_wait_env_evaluates_once(mocker):
    _patch_event(mocker)
    # No AIGATE_WAIT_SECONDS: evaluate once, never sleep, PENDING is red.
    mocker.patch.dict("os.environ", {"AIGATE_WAIT_SECONDS": ""}, clear=False)
    sleep = mocker.patch.object(cli.time, "sleep")
    ev = mocker.patch.object(cli, "_evaluate_head", return_value=_pending())
    assert cli.main(["gate"]) == 1
    assert sleep.call_count == 0
    assert ev.call_count == 1


def _retryable_failure():
    # Red now, but an approval could still land this run (missing, satisfiable).
    return Decision(
        outcome=FAILURE, title="needs approval", summary="x", retryable=True
    )


def _terminal_failure():
    # Red and will not change without a push (reviewer failed / unacceptable).
    return Decision(outcome=FAILURE, title="red", summary="x", retryable=False)


def test_gate_waits_for_a_late_human_approval(mocker):
    _patch_event(mocker)
    mocker.patch.dict(
        "os.environ", {"AIGATE_WAIT_SECONDS": "40", "AIGATE_POLL_SECONDS": "20"}
    )
    sleep = mocker.patch.object(cli.time, "sleep")
    ev = mocker.patch.object(
        cli, "_evaluate_head", side_effect=[_retryable_failure(), _success()]
    )
    assert cli.main(["gate"]) == 0  # the approval landed during the wait
    assert sleep.call_count == 1
    assert ev.call_count == 2


def test_gate_does_not_wait_on_a_terminal_failure(mocker):
    _patch_event(mocker)
    mocker.patch.dict(
        "os.environ", {"AIGATE_WAIT_SECONDS": "40", "AIGATE_POLL_SECONDS": "20"}
    )
    sleep = mocker.patch.object(cli.time, "sleep")
    ev = mocker.patch.object(cli, "_evaluate_head", return_value=_terminal_failure())
    assert cli.main(["gate"]) == 1
    assert sleep.call_count == 0  # terminal -> no spin
    assert ev.call_count == 1


def _approval(
    login, sha="abc", state="APPROVED", kind="User", at="2026-11-10T12:00:00Z"
):
    return {
        "id": 1,
        "user": {"login": login, "type": kind},
        "state": state,
        "commit_id": sha,
        "submitted_at": at,
    }


def _bugbot_found(n):
    """A neutral Bugbot run whose summary states its findings (live wording)."""
    return [
        Signal(
            app_slug=BUGBOT,
            name="Cursor Bugbot",
            conclusion="neutral",
            summary=f"**Final Result:** Bugbot completed review and found {n} "
            f"potential issue{'s' if n != 1 else ''}.",
        )
    ]


def _bugbot(conclusion):
    return [Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=conclusion)]


@pytest.mark.parametrize("ai", [None, FAILURE, PENDING])
def test_human_approval_stands_in_for_a_missing_or_red_ai_review(mocker, ai):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(ai) if ai else [])
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


@pytest.mark.parametrize("ai", [None, FAILURE, PENDING])
def test_human_fallback_success_still_posts_a_comment_with_no_prior_one(mocker, ai):
    # A human-fallback pass always comments, so it does not look like a clean
    # AI review.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(ai) if ai else [])
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    create = mocker.patch.object(github, "create_issue_comment")
    assert cli.main(["gate"]) == 0
    assert create.call_count == 1
    body = create.call_args.args[2]
    assert "@reviewer" in body
    if ai == FAILURE:
        # FAILURE with no summary is an unknown wording: count cannot be claimed as 0.
        assert "could not be determined" in body
    else:
        assert "0 AI review findings were left open" in body
    assert "overrides the AI review" in body


def test_human_fallback_comment_names_its_head_and_warns_it_can_go_stale(mocker):
    # Nothing re-runs the gate when the AI review concludes later, so the
    # comment names its commit and says it can go stale.
    _patch_event(mocker, head="c0ffee")
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(
        github, "pull_reviews", return_value=[_approval("reviewer", sha="c0ffee")]
    )
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "c0ffee" in body
    assert "does not re-run on its own" in body


def test_ordinary_failure_comment_has_no_stale_footer(mocker):
    # The stale-comment footer is only for the fallback case.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "does not re-run on its own" not in body
    assert post.call_args.args[4] == "failure"


def test_ordinary_clean_pass_still_gets_no_comment(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(SUCCESS))
    create = mocker.patch.object(github, "create_issue_comment")
    assert cli.main(["gate"]) == 0
    assert create.call_count == 0


def test_policy_success_after_human_fallback_still_names_the_fallback(mocker):
    # _enforce replaces the whole Decision and knows nothing about the human
    # fallback. The final comment must keep both the fallback's explanation
    # and the policy's outcome.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    mocker.patch.object(cli, "load_gate_config", return_value=(["bugbot"], object()))
    mocker.patch.object(
        cli,
        "_enforce",
        return_value=Decision(
            outcome=SUCCESS,
            title="AI review passed; human sign-off satisfied",
            summary="escalation requirements met",
        ),
    )
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@reviewer" in body
    assert "overrides the AI review" in body
    assert "escalation requirements met" in body
    # The policy's "AI review passed" title would contradict the fallback.
    assert "AI review passed" not in body


@pytest.mark.parametrize(
    "review, role",
    [
        (_approval("author"), "admin"),  # the author's own approval
        (_approval("reviewer", sha="old"), "write"),  # approves a stale commit
        (_approval("reviewer", kind="Bot"), "write"),  # a bot, not a human
        (_approval("reviewer", state="COMMENTED"), "write"),  # not an approval
        (_approval("reviewer", state="DISMISSED"), "write"),  # dismissed
        (_approval("reviewer"), "triage"),  # cannot merge, so cannot stand in
        (_approval("reviewer"), "read"),
        (_approval("reviewer"), None),
    ],
)
def test_human_fallback_rejects_unqualified_approvals(mocker, review, role):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(github, "pull_reviews", return_value=[review])
    mocker.patch.object(github, "repo_role", return_value=role)
    assert cli.main(["gate"]) == 1


def test_changes_requested_by_someone_else_does_not_block_an_approval(mocker):
    # One qualifying approval overrides the AI review. Another person's
    # CHANGES_REQUESTED is GitHub's own review rule, not this gate's.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot("cancelled"))
    mocker.patch.object(
        github,
        "pull_reviews",
        return_value=[
            _approval("reviewer"),
            _approval("other", state="CHANGES_REQUESTED", at="2026-12-09T12:05:00Z"),
        ],
    )
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@reviewer" in body and "@other" not in body
    assert "0 AI review findings were left open" in body
    assert post.call_args.args[5] == "Human approval in place of AI review"
    assert "overrides the AI review" in post.call_args.args[6]


def test_pre_retarget_approval_does_not_override_post_retarget_findings(mocker):
    # GitHub does not dismiss reviews when the base branch changes; an approval
    # given before retargeting must not override findings on the new diff.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot_found(1))
    mocker.patch.object(
        github,
        "pull_reviews",
        return_value=[_approval("reviewer", at="2026-11-10T12:00:00Z")],
    )
    mocker.patch.object(github, "last_base_change", return_value="2026-11-10T12:05:00Z")
    assert cli.main(["gate"]) == 1
    # An approval submitted after the retarget does override.
    mocker.patch.object(
        github,
        "pull_reviews",
        return_value=[_approval("reviewer", at="2026-11-10T12:10:00Z")],
    )
    assert cli.main(["gate"]) == 0


def test_human_approval_overrides_open_findings_under_escalation_policy_while_enforcing_named_requirements(
    mocker,
):
    # Real _enforce (not mocked): a qualifying human approval overrides open
    # findings under a policy: block, while named policy requirements
    # (security_dismissal_reviewers, escalation_paths, tier-3) stay enforced.
    def _open_thread(path: str) -> dict:
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {"login": "author"},
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": f"T_{path}",
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "path": path,
                                    "resolvedBy": None,
                                    "comments": {
                                        "nodes": [
                                            {
                                                "author": {"login": "cursor"},
                                                "url": "https://example.com/t1",
                                                "originalCommit": {"oid": "abc"},
                                            }
                                        ]
                                    },
                                }
                            ],
                        },
                    }
                }
            }
        }

    policy_with_dismissal = (
        "policy:\n"
        "  escalation_paths:\n"
        "    - paths: ['src/payments/**']\n"
        "      reviewers: '@example-org/payments-owners'\n"
        "  security_dismissal_reviewers: '@example-org/prodsec'\n"
    )
    teams = {
        ("example-org", "prodsec"): frozenset({"carol"}),
        ("example-org", "payments-owners"): frozenset({"dave"}),
    }

    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=policy_with_dismissal)
    mocker.patch.object(github, "signals_for", return_value=_bugbot_found(1))
    mocker.patch.object(github, "changed_paths", return_value=["src/app.py"])
    mocker.patch.object(
        github, "review_threads", return_value=_open_thread("src/app.py")
    )
    mocker.patch.object(
        github, "team_members", side_effect=lambda org, slug: teams[(org, slug)]
    )

    # 1. With security_dismissal_reviewers set, a write-access approver outside
    #    that team is still blocked by the named requirement (not stuck PENDING).
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Human sign-off required" in body
    assert "@example-org/prodsec" in body
    assert "Waiting for reviewer findings to be resolved" not in body

    # 2. A member of security_dismissal_reviewers approving overrides the open
    #    finding and turns the gate green, naming the approver and count.
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("carol")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@carol" in body
    assert "1 AI review finding was left open" in body
    assert "overrides the AI review" in body
    assert "escalation policy also satisfied" in post.call_args.args[5]

    # 3. On an escalation path, prodsec alone is not enough: the path reviewer
    #    must also approve.
    mocker.patch.object(
        github, "changed_paths", return_value=["src/payments/charge.py"]
    )
    mocker.patch.object(
        github, "review_threads", return_value=_open_thread("src/payments/charge.py")
    )
    assert cli.main(["gate"]) == 1
    assert "@example-org/payments-owners" in _gate_comment()
    mocker.patch.object(
        github,
        "pull_reviews",
        return_value=[_approval("carol"), _approval("dave")],
    )
    assert cli.main(["gate"]) == 0

    # 4. Without security_dismissal_reviewers, any qualifying write-access
    #    human overrides an open finding off escalation paths (and satisfies
    #    tier-3), while escalation_paths still requires its named reviewer.
    policy_paths_only = (
        "policy:\n"
        "  escalation_paths:\n"
        "    - paths: ['src/payments/**']\n"
        "      reviewers: '@example-org/payments-owners'\n"
    )
    mocker.patch.object(github, "read_config_text", return_value=policy_paths_only)
    mocker.patch.object(github, "changed_paths", return_value=["infra/aws/main.tf"])
    mocker.patch.object(
        github, "review_threads", return_value=_open_thread("infra/aws/main.tf")
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "@reviewer" in body
    assert "1 AI review finding was left open" in body
    assert "Risk tier 3" in body

    mocker.patch.object(
        github, "changed_paths", return_value=["src/payments/charge.py"]
    )
    mocker.patch.object(
        github, "review_threads", return_value=_open_thread("src/payments/charge.py")
    )
    assert cli.main(["gate"]) == 1
    assert "@example-org/payments-owners" in _gate_comment()


def test_human_fallback_does_not_claim_zero_when_findings_were_deleted_or_truncated(
    mocker,
):
    # Deleted threads: Bugbot reported 2 findings, 0 threads remain.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot_found(2))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "could not be determined" in body
    assert "0 AI review findings were left open" not in body

    # Truncated threads (> MAX_REVIEW_THREADS).
    mocker.patch.object(
        github,
        "review_threads",
        return_value={
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {"login": "author"},
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": True},
                            "nodes": [],
                        },
                    }
                }
            }
        },
    )
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "could not be determined" in body
    assert "0 AI review findings were left open" not in body


def test_human_fallback_counts_open_findings_when_a_second_reviewer_also_failed(mocker):
    # Bugbot reported findings AND a second required reviewer failed, so
    # findings_only is False and _with_open_findings supplies the count.
    from aigate.reviewers import Reviewer

    _patch_event(mocker)
    mocker.patch.dict(
        REVIEWERS,
        {
            "second": Reviewer(
                key="second",
                label="Second",
                app_slug="second-bot",
                check_name="Second Review",
                has_threads=False,
            )
        },
    )
    mocker.patch.object(
        github, "read_config_text", return_value="reviewers: [bugbot, second]\n"
    )
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            *_bugbot_found(2),
            Signal(
                app_slug="second-bot",
                name="Second Review",
                conclusion=FAILURE,
            ),
        ],
    )
    mocker.patch.object(
        github,
        "review_threads",
        return_value={
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {"login": "author"},
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "id": f"T{i}",
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "path": f"src/f{i}.py",
                                    "resolvedBy": None,
                                    "comments": {
                                        "nodes": [
                                            {
                                                "author": {"login": "cursor"},
                                                "url": f"https://example.com/t{i}",
                                                "originalCommit": {"oid": "abc"},
                                            }
                                        ]
                                    },
                                }
                                for i in (1, 2)
                            ],
                        },
                    }
                }
            }
        },
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    body = _gate_comment()
    assert "2 AI review findings were left open" in body


def test_human_fallback_counts_only_the_latest_stance(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(
        github,
        "pull_reviews",
        return_value=[
            _approval("reviewer", at="2026-11-10T12:00:00Z"),
            _approval("reviewer", state="CHANGES_REQUESTED", at="2026-11-10T12:05:00Z"),
        ],
    )
    assert cli.main(["gate"]) == 1


def test_human_fallback_fails_closed_when_the_author_is_unknown(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    mocker.patch.object(
        github, "pull_author", side_effect=github.GitHubError("unreadable")
    )
    assert cli.main(["gate"]) == 1


def test_human_fallback_keeps_the_ai_verdict_when_a_role_is_unreadable(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    mocker.patch.object(github, "repo_role", side_effect=github.GitHubError("403"))
    assert cli.main(["gate"]) == 1


def test_red_gate_says_a_human_approval_would_satisfy_it(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    assert cli.main(["gate"]) == 1
    assert "write access who is not the PR author" in post.call_args.args[6]


def test_evaluate_without_fallback_ignores_human_approval(mocker):
    # human_fallback=False judges on the AI review alone.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    pull = github.PullRef(1, "abc", "main", OPENED)
    assert cli.evaluate("o/r", pull, "cursor", human_fallback=False).outcome == FAILURE
    assert cli.evaluate("o/r", pull, "cursor").outcome == SUCCESS


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"permission": "write", "role_name": "maintain"}, "write"),
        ({"permission": "write", "role_name": "release-manager"}, "write"),
        ({"permission": "read", "role_name": "triage"}, "read"),
        ({"permission": "admin", "role_name": "admin"}, "admin"),
    ],
)
def test_repo_role_reads_the_base_permission_not_the_role_name(
    mocker, payload, expected
):
    # role_name can be a custom role; permission is always a base role.
    mocker.patch.object(github, "gh_json", return_value=payload)
    assert github.repo_role("o/r", "someone") == expected


# --- the gate comment points the author at the exact next step -----------------


def _gate_comment():
    return github.create_issue_comment.call_args.args[2]  # type: ignore[attr-defined]


def test_red_gate_links_each_unresolved_finding(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot_found(1))

    def thread(path, url, resolved):
        return {
            "id": path,
            "isResolved": resolved,
            "isOutdated": False,
            "path": path,
            "resolvedBy": None,
            "comments": {
                "nodes": [
                    {
                        "url": url,
                        "author": {"login": "cursor"},
                        "originalCommit": {"oid": "abc"},  # posted on the head
                    }
                ]
            },
        }

    payload = {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {"login": "author"},
                    "reviewThreads": {
                        "nodes": [
                            thread("src/a.rs", "https://x/1", False),
                            thread("src/b.rs", "https://x/2", True),
                        ]
                    },
                }
            }
        }
    }
    mocker.patch.object(github, "review_threads", return_value=payload)
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Unresolved findings (1):" in body
    assert "[`src/a.rs`](https://x/1)" in body
    # b.rs is resolved, so not in the open list; resolved by no maintainer, it
    # is named as not accepted instead.
    open_block = body[body.index("Unresolved findings") :].split("\n\n")[0]
    assert "src/b.rs" not in open_block
    assert "[`src/b.rs`](https://x/2), resolved by someone" in body
    # The list sits above the steps, not after them.
    assert body.index("Unresolved findings") < body.index("**What to do:**")


def test_the_findings_block_renders_a_hostile_path_safely(mocker):
    # The link text is the PR's path, rendered through
    # aigate.render so it cannot close the link or start a workflow command.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot("neutral"))
    hostile = "src/a.rs](https://evil)\n::warning::x`"
    payload = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "id": "T1",
                                "isResolved": False,
                                "isOutdated": False,
                                "path": hostile,
                                "resolvedBy": None,
                                "comments": {
                                    "nodes": [
                                        {
                                            "url": "https://x/1",
                                            "author": {"login": "cursor"},
                                        }
                                    ]
                                },
                            }
                        ],
                    },
                }
            }
        }
    }
    mocker.patch.object(github, "review_threads", return_value=payload)
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    from aigate.render import safe_inline

    assert f"- [{safe_inline(hostile)}](https://x/1)" in body
    assert hostile not in body
    assert "](https://evil)" not in body.replace(safe_inline(hostile), "")
    assert not any(line.startswith("::") for line in body.splitlines())


def test_unreadable_threads_keep_the_verdict(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot("neutral"))
    mocker.patch.object(
        github, "review_threads", side_effect=github.GitHubError("graphql")
    )
    assert cli.main(["gate"]) == 1
    assert "Unresolved findings" not in _gate_comment()


def test_red_gate_links_the_rerun_button(mocker, monkeypatch):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot("neutral"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    # Explicit: a runner (or a test run) may carry another server.
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.delenv("AIGATE_RERUN_INSTRUCTION", raising=False)
    assert cli.main(["gate"]) == 1
    assert "[Re-run the gate](https://github.com/o/r/actions/runs/42)" in (
        _gate_comment()
    )


def test_timed_out_wait_says_it_stopped_waiting(mocker, monkeypatch):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(PENDING))
    mocker.patch.object(cli.time, "sleep")
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "900")
    monkeypatch.setenv("AIGATE_POLL_SECONDS", "900")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "stopped waiting after 15 minutes" in body
    # Nobody has to click "Re-run jobs": the approver does it.
    assert "This re-runs automatically" in body
    assert "You don't need to re-run it." in body


def test_config_error_says_fix_it_on_the_base_branch(mocker):
    _patch_event(mocker, base="main")
    mocker.patch.object(github, "read_config_text", return_value="reviewers: []\n")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "on `main` in its own pull request" in body
    assert "could not decide" in body


def test_draft_fails_at_once_and_says_mark_it_ready(mocker, monkeypatch, capsys):
    # Outside a workflow run first, whatever runs the tests (CI sets it).
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    _patch_event(mocker)
    github.pull_detail.return_value["draft"] = True  # type: ignore[attr-defined]
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    sleep = mocker.patch.object(cli.time, "sleep")
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "900")
    assert cli.main(["gate"]) == 1
    sleep.assert_not_called()
    body = _gate_comment()
    assert "Draft pull request — nothing to fix yet" in body
    assert "Nothing is wrong with the change." in body
    assert "Ready for review" in body
    assert "re-runs on its own. You don't need to re-run it." in body
    assert "stopped waiting" not in body
    # No "Re-run jobs" button for a draft: re-running cannot help until it
    # is ready, and then it happens on its own.
    assert "Re-run the gate" not in body
    # A notice annotation, not an error, in a workflow run's log only.
    assert "::notice" not in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert cli.main(["gate"]) == 1
    assert f"::notice title={cli.CHECK_RUN_NAME}::{cli.DRAFT_TITLE}" in (
        capsys.readouterr().out
    )


def test_a_forks_draft_keeps_the_button_for_its_maintainer(mocker, monkeypatch):
    # Daybreak/Bugbot: the bot never re-runs a fork's gate, so nothing may
    # promise it, and the re-run button stays.
    _patch_event(mocker, head_repo="someone/r")
    github.pull_detail.return_value["draft"] = True  # type: ignore[attr-defined]
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "from a fork, so the bot does not re-run its gate" in body
    assert "You don't need to re-run it" not in body
    assert "[Re-run the gate](https://github.com/o/r/actions/runs/42)" in body


def test_a_forks_timed_out_wait_says_a_maintainer_re_runs_it(mocker, monkeypatch):
    _patch_event(mocker, head_repo="someone/r")
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(PENDING))
    mocker.patch.object(cli.time, "sleep")
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "900")
    monkeypatch.setenv("AIGATE_POLL_SECONDS", "900")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "a maintainer re-runs it" in body
    assert "This re-runs automatically" not in body


def test_an_event_without_a_pull_request_reads_the_head_repo_live(mocker):
    # Bugbot: a check-run event names no pull request; the same-repository
    # pull request must not be told a maintainer re-runs it.
    mocker.patch.object(
        cli.github, "pull_detail", return_value={"head": {"repo": {"full_name": "o/r"}}}
    )
    pull = cli._with_head_repo("o/r", 7, {}, {"check_run": {"id": 1}})
    assert cli._from_fork("o/r", pull) is False
    cli.github.pull_detail.assert_called_once_with("o/r", 7)
    # Known already: nothing read.
    cli.github.pull_detail.reset_mock()
    known = {"head": {"repo": {"full_name": "someone/r"}}}
    assert cli._with_head_repo("o/r", 7, known, {}) is known
    cli.github.pull_detail.assert_not_called()


def test_a_green_gate_reads_nothing_for_the_fork_text(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(SUCCESS))
    looked = mocker.patch.object(cli, "_with_head_repo")
    assert cli.main(["gate"]) == 0
    looked.assert_not_called()


def test_an_unreadable_head_repository_counts_as_a_fork():
    assert cli._from_fork("o/r", {}) is True
    assert cli._from_fork("o/r", {"head": {"repo": {"full_name": "O/R"}}}) is False


def test_draft_that_bugbot_did_review_is_judged_normally(mocker):
    _patch_event(mocker)
    github.pull_detail.return_value["draft"] = True  # type: ignore[attr-defined]
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot("neutral"))
    assert cli.main(["gate"]) == 1
    assert "Cursor Bugbot found issues" in _gate_comment()


def test_rerun_after_marking_ready_reads_the_live_draft_state(mocker, monkeypatch):
    # A re-run replays the original event, still saying draft: true.
    _patch_event(mocker)
    github.read_event.return_value["pull_request"]["draft"] = True  # type: ignore[attr-defined]
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        # The last read is every run on the head, for findings a re-run hid.
        side_effect=[_bugbot(PENDING), _bugbot(SUCCESS), _bugbot(SUCCESS)],
    )
    mocker.patch.object(cli.time, "sleep")
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "60")
    assert cli.main(["gate"]) == 0


def test_a_push_mid_wait_stops_the_old_run_and_posts_nothing(mocker, monkeypatch):
    post = _patch_event(mocker, head="old")
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(PENDING))
    sleep = mocker.patch.object(cli.time, "sleep")
    github.pull_detail.return_value = {"head": {"sha": "new"}, "draft": False}  # type: ignore[attr-defined]
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "900")
    assert cli.main(["gate"]) == 1
    assert sleep.call_count == 1  # stopped at the first poll, not after 15 min
    post.assert_not_called()
    github.create_issue_comment.assert_not_called()  # type: ignore[attr-defined]


def test_a_policy_refusal_is_not_called_a_github_problem(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", side_effect=lambda s, r, p: None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(SUCCESS))
    mocker.patch.object(cli, "load_gate_config", return_value=(["bugbot"], object()))
    mocker.patch.object(
        cli, "_enforce", side_effect=github.GitHubRefusalError("more than 100 threads")
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "cannot be judged automatically" in body
    assert "not your change" not in body
    # Re-running hits the same refusal, so it must not promise that it helps.
    assert "then re-run" not in body
    assert "repository administrator" in body


def test_all_threads_resolved_by_no_maintainer_says_they_are_not_accepted(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot_found(1))
    node = {
        "id": "t",
        "isResolved": True,
        "isOutdated": False,
        "path": "a.rs",
        "resolvedBy": None,
        "comments": {
            "nodes": [
                {
                    "url": "u",
                    "author": {"login": "cursor"},
                    "originalCommit": {"oid": "abc"},  # posted on the head
                }
            ]
        },
    }
    mocker.patch.object(
        github,
        "review_threads",
        return_value={
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {"login": "a"},
                        "reviewThreads": {"nodes": [node]},
                    }
                }
            }
        },
    )
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "AI review findings not accepted" in body
    assert "resolved by someone" in body
    assert "GitHub does not say who resolved them" in body
    assert "a maintainer of the repository" in body
    # Not the "all threads resolved, ask for a fresh review" step: a re-run
    # without a push no longer clears findings on the same commit.
    assert "threads are resolved" not in body


def test_unreadable_live_pr_mid_wait_keeps_waiting(mocker, monkeypatch):
    # An unreadable PR is not "pushed past": fail toward judging, not quitting.
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        # The last read is every run on the head, for findings a re-run hid.
        side_effect=[_bugbot(PENDING), _bugbot(SUCCESS), _bugbot(SUCCESS)],
    )
    mocker.patch.object(cli.time, "sleep")
    mocker.patch.object(github, "pull_detail", side_effect=github.GitHubError("502"))
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "60")
    assert cli.main(["gate"]) == 0


def test_a_draft_bugbot_is_already_reviewing_is_waited_for(mocker, monkeypatch):
    # e.g. someone posted `bugbot run` on the draft: don't abort that review.
    _patch_event(mocker)
    github.pull_detail.return_value["draft"] = True  # type: ignore[attr-defined]
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        side_effect=[
            _bugbot(PENDING),
            _bugbot(PENDING),
            _bugbot(SUCCESS),
            _bugbot(SUCCESS),
        ],
    )
    mocker.patch.object(cli.time, "sleep")
    monkeypatch.setenv("AIGATE_WAIT_SECONDS", "60")
    assert cli.main(["gate"]) == 0


def test_a_policy_refusal_offers_no_rerun_link(mocker, monkeypatch):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", side_effect=lambda s, r, p: None)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(SUCCESS))
    mocker.patch.object(cli, "load_gate_config", return_value=(["bugbot"], object()))
    mocker.patch.object(
        cli, "_enforce", side_effect=github.GitHubRefusalError("more than 100 threads")
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    assert cli.main(["gate"]) == 1
    body = _gate_comment()
    assert "Re-run the gate" not in body
    assert "repository administrator" in body


def test_a_config_error_still_offers_the_rerun_link(mocker, monkeypatch):
    _patch_event(mocker, base="main")
    mocker.patch.object(github, "read_config_text", return_value="reviewers: []\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    assert cli.main(["gate"]) == 1
    assert "Re-run the gate" in _gate_comment()


def test_evaluate_with_a_pre_read_config_does_not_read_it_again(mocker):
    read = mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    pull = github.PullRef(1, "deadbeef", "main", "2000-01-01T00:00:00Z")
    decision = cli.evaluate(
        "o/r", pull, "cursor[bot]", human_fallback=False, gate_text=None
    )
    assert decision.outcome == SUCCESS
    read.assert_not_called()
    # Unset, it reads the file itself, from the base branch.
    cli.evaluate("o/r", pull, "cursor[bot]", human_fallback=False)
    read.assert_called_once_with("o/r", "main", cli.GATE_CONFIG_PATH)


def test_post_check_run_false_skips_the_check_but_not_the_verdict(mocker, monkeypatch):
    # The org-required workflow has no checks: write; its job status is the
    # gate. Posting only logged "could not post … 403" on every run.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])  # PENDING -> red
    monkeypatch.setenv("AIGATE_POST_CHECK_RUN", "false")
    assert cli.main(["gate"]) == 1
    post.assert_not_called()
    assert "Waiting for AI review" in _gate_comment()  # the comment still explains
    monkeypatch.setenv("AIGATE_POST_CHECK_RUN", "true")
    assert cli.main(["gate"]) == 1
    post.assert_called_once()


def _result(capsys) -> dict:
    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{") and cli.RESULT_EVENT in line
    ]
    assert len(lines) == 1, lines
    return json.loads(lines[0])


def test_the_result_line_is_off_unless_asked_for(mocker, capsys):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    cli.main(["gate"])
    assert cli.RESULT_EVENT not in capsys.readouterr().out


def test_the_result_line_names_the_posted_check_run(mocker, monkeypatch, capsys):
    post = _patch_event(mocker)
    post.return_value = 4242
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    mocker.patch.object(github, "last_base_change", return_value=None)
    mocker.patch.object(github, "other_pulls_containing", return_value=[])
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 0
    result = _result(capsys)
    assert result["outcome"] == SUCCESS and result["posted"] is True
    assert result["check_run_id"] == 4242 and result["head_sha"] == "abc"
    assert result["pushed_past"] is False and result["transient"] is False


def test_a_failed_post_is_reported_as_not_posted(mocker, monkeypatch, capsys):
    post = _patch_event(mocker)
    post.side_effect = github.GitHubError("HTTP 403")
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 1
    result = _result(capsys)
    assert result["posted"] is False and result["check_run_id"] is None


def test_an_unreadable_config_is_transient_in_the_result(mocker, monkeypatch, capsys):
    _patch_event(mocker).return_value = 7
    mocker.patch.object(
        github, "read_config_text", side_effect=github.GitHubError("HTTP 502")
    )
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    result = _result(capsys)
    assert result["outcome"] == "failure" and result["transient"] is True
    assert result["title"] == cli.COULD_NOT_DECIDE_TITLE


def test_not_indexed_yet_is_flagged(mocker, monkeypatch, capsys):
    _patch_event(mocker).return_value = 7
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    mocker.patch.object(github, "last_base_change", return_value=None)
    mocker.patch.object(
        github,
        "other_pulls_containing",
        side_effect=github.NotIndexedYetError("not listed yet"),
    )
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    result = _result(capsys)
    assert result["outcome"] == "pending" and result["not_indexed"] is True


def test_a_moved_head_is_reported_and_nothing_posted(mocker, monkeypatch, capsys):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    mocker.patch.object(
        github, "pull_detail", return_value={"head": {"sha": "newer"}, "draft": False}
    )
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 1
    post.assert_not_called()
    result = _result(capsys)
    assert result["pushed_past"] is True and result["posted"] is False


def test_the_comment_can_be_switched_off(mocker, monkeypatch):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    monkeypatch.setenv("AIGATE_POST_COMMENT", "false")
    cli.main(["gate"])
    github.list_issue_comments.assert_not_called()
    github.create_issue_comment.assert_not_called()


ACTIONS_ENV = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_RUN_ID": "1",
    "GITHUB_SERVER_URL": "https://github.example",
    "GITHUB_REPOSITORY": "o/r",
}


@pytest.mark.parametrize("in_actions", [False, True], ids=["plain", "actions-env"])
def test_the_rerun_instruction_can_be_replaced(mocker, monkeypatch, in_actions):
    # Both ways, explicitly: CI sets the Actions variables, a laptop does not.
    for name, value in ACTIONS_ENV.items():
        if in_actions:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    post = _patch_event(mocker)
    mocker.patch.object(
        github, "read_config_text", side_effect=github.GitHubError("HTTP 502")
    )
    cli.main(["gate"])
    default = post.call_args.args[6]
    assert "Re-run the gate; if it keeps failing" in default
    # The workflow run's own re-run link appears only inside Actions.
    assert ("actions/runs/1" in default) is in_actions
    monkeypatch.setenv("AIGATE_RERUN_INSTRUCTION", "comment `/ai-gate check`")
    cli.main(["gate"])
    summary = post.call_args.args[6]
    assert "Comment `/ai-gate check`; if it keeps failing" in summary
    # Not a workflow run: no run link and no "Re-run jobs" text, whatever the
    # environment says.
    assert "re-run" not in summary.lower() and "actions/runs" not in summary


def _identity_mocks(mocker, states):
    """pull_detail answers ``states`` in turn (the start, then before the post)."""

    def detail(slug, number):
        state = states.pop(0) if len(states) > 1 else states[0]
        return {
            "state": state.get("state", "open"),
            "draft": False,
            "head": {"sha": state.get("head", "abc")},
            "base": {
                "ref": state.get("base", "main"),
                "repo": {"default_branch": state.get("default", "main")},
            },
            "stack": state.get("stack"),
        }

    mocker.patch.object(github, "pull_detail", side_effect=detail)


@pytest.mark.parametrize(
    "later,why",
    [
        ({"base": "side"}, "base main -> side"),
        ({"state": "closed"}, "state closed"),
    ],
)
def test_a_retarget_before_the_post_posts_nothing(
    mocker, monkeypatch, capsys, later, why
):
    post = _green_gate(mocker)
    _identity_mocks(mocker, [{}, {}, later])
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 1
    post.assert_not_called()
    result = _result(capsys)
    assert result["posted"] is False and result["stale"] == why


def test_a_retarget_away_and_back_posts_nothing(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    _identity_mocks(mocker, [{}])
    mocker.patch.object(
        github,
        "last_base_change",
        side_effect=[None, None, "2026-11-20T10:00:00Z"],
    )
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    post.assert_not_called()
    assert _result(capsys)["stale"] == "retargeted"


def test_default_branch_only(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    _identity_mocks(mocker, [{"base": "side", "default": "main"}])
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_DEFAULT_BRANCH_ONLY", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    # The event says main; the live PR is into side from the start.
    cli.main(["gate"])
    post.assert_not_called()


def test_a_stacked_pull_request_onto_the_default_branch_posts(
    mocker, monkeypatch, capsys
):
    # Its own base is the branch of the pull request below; the stack lands
    # on main, whose rules GitHub applies to it.
    post = _green_gate(mocker)
    _identity_mocks(mocker, [{"base": "feature-1", "stack": {"base": {"ref": "main"}}}])
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_DEFAULT_BRANCH_ONLY", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 0
    post.assert_called_once()
    assert _result(capsys)["stale"] is None


def test_a_stack_onto_another_branch_posts_nothing(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    _identity_mocks(
        mocker, [{"base": "feature-1", "stack": {"base": {"ref": "release-1"}}}]
    )
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_DEFAULT_BRANCH_ONLY", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    post.assert_not_called()


def test_an_unchanged_pull_request_posts(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    _identity_mocks(mocker, [{}])
    monkeypatch.setenv("AIGATE_RECHECK_BEFORE_POST", "true")
    monkeypatch.setenv("AIGATE_DEFAULT_BRANCH_ONLY", "true")
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 0
    post.assert_called_once()
    assert _result(capsys)["stale"] is None


def test_without_the_switch_nothing_is_re_read(mocker, monkeypatch):
    _green_gate(mocker)
    monkeypatch.delenv("AIGATE_RECHECK_BEFORE_POST", raising=False)
    calls = []
    mocker.patch.object(
        github,
        "last_base_change",
        side_effect=lambda *a: calls.append(a) or None,
    )
    cli.main(["gate"])
    assert len(calls) == 1  # only the evaluation's own read


def _green_gate(mocker):
    post = _patch_event(mocker)
    post.return_value = 4242
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(
        github,
        "signals_for",
        return_value=[
            Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)
        ],
    )
    mocker.patch.object(github, "last_base_change", return_value=None)
    mocker.patch.object(github, "other_pulls_containing", return_value=[])
    return post


def test_an_unchanged_verdict_reuses_the_known_run(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    assert cli.main(["gate"]) == 0
    first = _result(capsys)
    known = {
        "id": 77,
        "head_sha": "abc",
        "status": "completed",
        "conclusion": "success",
        "title": first["title"],
        "summary": first["summary"],
    }
    monkeypatch.setenv("AIGATE_UNCHANGED_CHECK_RUN", json.dumps(known))
    post.reset_mock()
    assert cli.main(["gate"]) == 0
    post.assert_not_called()
    result = _result(capsys)
    assert result["check_run_id"] == 77 and result["reused"] is True
    assert result["posted"] is True


@pytest.mark.parametrize(
    "change",
    [
        {"conclusion": "failure"},
        {"title": "other"},
        {"summary": "other"},
        {"head_sha": "def"},
        {"status": "in_progress"},
        {"id": "77"},
    ],
)
def test_any_difference_posts_a_new_run(mocker, monkeypatch, capsys, change):
    post = _green_gate(mocker)
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    first = _result(capsys)
    known = {
        "id": 77,
        "head_sha": "abc",
        "status": "completed",
        "conclusion": "success",
        "title": first["title"],
        "summary": first["summary"],
        **change,
    }
    monkeypatch.setenv("AIGATE_UNCHANGED_CHECK_RUN", json.dumps(known))
    post.reset_mock()
    cli.main(["gate"])
    post.assert_called_once()
    result = _result(capsys)
    assert result["check_run_id"] == 4242 and result["reused"] is False


def test_a_malformed_known_run_posts(mocker, monkeypatch, capsys):
    post = _green_gate(mocker)
    monkeypatch.setenv("AIGATE_UNCHANGED_CHECK_RUN", "{not json")
    cli.main(["gate"])
    post.assert_called_once()


def test_a_config_file_replaces_the_repositorys_entirely(tmp_path, monkeypatch, mocker):
    run = mocker.patch.object(github.subprocess, "run")
    path = tmp_path / "gate.yml"
    path.write_text("reviewers:\n  - bugbot\n")
    monkeypatch.setenv("AIGATE_CONFIG_FILE", str(path))
    assert github.read_config_text("o/r", "main", ".github/ai-gate.yml") == (
        "reviewers:\n  - bugbot\n"
    )
    run.assert_not_called()  # the repository's file is never fetched
    # Any other file is read from the repository as always.
    run.return_value = mocker.Mock(returncode=1, stdout="", stderr="HTTP 404")
    assert github.read_config_text("o/r", "main", ".github/CODEOWNERS") is None
    run.assert_called_once()


def test_an_unreadable_config_file_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("AIGATE_CONFIG_FILE", str(tmp_path / "missing.yml"))
    with pytest.raises(github.GitHubError, match="unreadable"):
        github.read_config_text("o/r", "main", ".github/ai-gate.yml")


def test_without_it_the_repository_file_is_read(mocker, monkeypatch):
    monkeypatch.delenv("AIGATE_CONFIG_FILE", raising=False)
    run = mocker.patch.object(
        github.subprocess,
        "run",
        return_value=mocker.Mock(returncode=1, stdout="", stderr="HTTP 404"),
    )
    assert github.read_config_text("o/r", "main", ".github/ai-gate.yml") is None
    run.assert_called_once()


def test_a_summary_note_ends_the_summary(mocker, monkeypatch):
    post = _green_gate(mocker)
    monkeypatch.setenv("AIGATE_SUMMARY_NOTE", "Configuration: provided centrally.")
    cli.main(["gate"])
    assert post.call_args.args[6].endswith("\n\nConfiguration: provided centrally.")


def test_post_check_run_returns_the_new_runs_id(mocker):
    proc = mocker.Mock(returncode=0, stdout='{"id": 99, "name": "ai-review-gate"}')
    mocker.patch.object(github.subprocess, "run", return_value=proc)
    assert (
        github.post_check_run(
            "o/r", "abc", "ai-review-gate", "completed", "success", "t", "s"
        )
        == 99
    )
    proc.stdout = ""
    assert (
        github.post_check_run(
            "o/r", "abc", "ai-review-gate", "completed", "success", "t", "s"
        )
        is None
    )


def _required_workflow_path() -> tuple[Path, str]:
    # Beside the action in the monorepo (.github/actions/ai-gate/../../workflows)
    # or at the repository root of the standalone public copy; which one it is
    # decides the exact `uses:` the workflow may carry.
    private = ACTION.parent.parent.parent / "workflows" / "ai-gate-required.yml"
    if private.exists():
        return private, "private"
    public = _ROOT / ".github" / "workflows" / "ai-gate-required.yml"
    if public.exists():
        return public, "public"
    pytest.skip("no org-required workflow beside this copy of the action")


# What the org-required workflow may contain, and nothing else. It runs on
# pull_request_target with a write-capable token in the base repository, so
# its whole execution boundary is pinned here: one job, one step, the trusted
# action, literal inputs, no checkout, no shell, no expression but the integer
# PR number in the concurrency group, no permission beyond the three.
ALLOWED_EXPRESSIONS = {"github.event.pull_request.number || github.run_id"}
ALLOWED_PERMISSIONS = {"contents": "read", "checks": "read", "pull-requests": "write"}
ALLOWED_WITH = {"mode", "wait-seconds", "post-check-run"}

# The one action each copy of the workflow may run, at @main of its OWN
# repository: the org ruleset reads the workflow itself from refs/heads/main,
# so main is already the trust root and an action at @main has the same
# protection. A tag, a sha or any other ref is refused.
EXACT_ACTION = {
    "private": "ClickHouse/security-integrations/.github/actions/ai-gate",
    "public": "ClickHouse/ai-gate",
}
TRUSTED_REF = "main"


def test_the_org_required_workflow_runs_the_trusted_action_at_main_and_has_no_checks_write():
    required, copy = _required_workflow_path()
    text = required.read_text()
    workflow = yaml.safe_load(text)
    on = workflow.get(True, workflow.get("on"))  # PyYAML reads `on:` as True
    assert set(on) == {"pull_request_target"}
    assert set(on["pull_request_target"].get("types", [])) <= {
        "opened",
        "synchronize",
        "reopened",
    }
    assert workflow["permissions"] == ALLOWED_PERMISSIONS
    assert set(workflow["jobs"]) == {"gate"}
    job = workflow["jobs"]["gate"]
    assert set(job) <= {"runs-on", "steps"} and job["runs-on"] == "ubuntu-latest"
    assert "if" not in job
    (step,) = job["steps"]
    assert set(step) <= {"uses", "with"}
    assert "run" not in step and "checkout" not in step["uses"]
    # Exactly this repository's action at @main — the trust root the ruleset
    # already reads the workflow from. Nothing else: not a tag, not a sha, not
    # another repository's copy.
    assert step["uses"] == f"{EXACT_ACTION[copy]}@{TRUSTED_REF}", step["uses"]
    if copy == "public":
        assert "security-integrations" not in step["uses"]
    assert step["with"]["mode"] == "enforce"
    assert step["with"]["post-check-run"] == "false"
    assert set(step["with"]) <= ALLOWED_WITH
    assert all(isinstance(v, str) and "${{" not in v for v in step["with"].values())
    # No expression anywhere but the concurrency group's integer PR number
    # (DOTALL: a multi-line expression would otherwise slip past).
    expressions = {
        " ".join(m.split()) for m in re.findall(r"\$\{\{(.*?)\}\}", text, re.S)
    }
    assert expressions <= ALLOWED_EXPRESSIONS, expressions
    assert workflow["concurrency"]["cancel-in-progress"] is False
    # Nothing else that executes or widens: no env, container, services,
    # defaults, outputs, or a second workflow trigger.
    assert set(workflow) <= {True, "on", "name", "permissions", "concurrency", "jobs"}
    assert "env:" not in text and "container:" not in text and "services:" not in text
    assert "actions/checkout" not in text


def test_evaluate_with_prefetched_signals_reads_only_the_run_history(mocker):
    # The caller's latest runs decide; a pass also reads every run on the head
    # (filter=all), for findings a clean re-run hid.
    read = mocker.patch.object(github, "signals_for", return_value=[])
    pull = github.PullRef(1, "deadbeef", "main", "2000-01-01T00:00:00Z")
    signals = [Signal(app_slug=BUGBOT, name="Cursor Bugbot", conclusion=SUCCESS)]
    decision = cli.evaluate(
        "o/r",
        pull,
        "cursor[bot]",
        human_fallback=False,
        gate_text=None,
        signals=signals,
    )
    assert decision.outcome == SUCCESS
    read.assert_called_once_with("o/r", "deadbeef", all_runs=True)


def test_call_counts_classify_rest_search_and_graphql(mocker):
    mocker.patch.object(
        github.subprocess,
        "run",
        return_value=mocker.Mock(returncode=0, stdout="[]", stderr=""),
    )
    github.reset_call_counts()
    github._run(["gh", "api", "repos/o/r/pulls/1"], capture_output=True, text=True)
    github._run(
        ["gh", "api", "search/issues", "--method", "GET"],
        capture_output=True,
        text=True,
    )
    github._run(
        ["gh", "api", "graphql", "-f", "query=x"], capture_output=True, text=True
    )
    assert github.call_counts() == {"rest": 1, "search": 1, "graphql": 1}
    github.reset_call_counts()
    assert github.call_counts() == {"rest": 0, "search": 0, "graphql": 0}


@pytest.mark.parametrize(
    "path, template",
    [
        ("repos/o/r/pulls/7/reviews?per_page=100", "repos/*/*/pulls/*/reviews"),
        ("repos/o/r/contents/.github/ai-gate.yml", "repos/*/*/contents/*"),
        ("repos/o/r/compare/a...b", "repos/*/*/compare/*"),
        ("/repos/o/r/commits/abc123/check-runs", "repos/*/*/commits/*/check-runs"),
        ("search/issues?q=sha", "search/issues"),
        ("orgs/acme/teams/sec/members", "orgs/*/teams/*/members"),
        (
            "repos/o/r/collaborators/alice/permission",
            "repos/*/*/collaborators/*/permission",
        ),
        ("repos/o/r", "repos/*/*"),
        ("graphql", "graphql"),
    ],
)
def test_a_call_is_recorded_as_a_template_with_no_names(path, template):
    assert github.path_template(path) == template


@pytest.mark.parametrize(
    "cmd, method, endpoint",
    [
        (["gh", "api", "repos/o/r/pulls/1"], "GET", "repos/o/r/pulls/1"),
        (["gh", "api", "--paginate", "repos/o/r/files"], "GET", "repos/o/r/files"),
        (
            ["gh", "api", "-X", "POST", "repos/o/r/check-runs", "-f", "name=x"],
            "POST",
            "repos/o/r/check-runs",
        ),
        (
            ["gh", "api", "repos/o/r/contents/x", "--method", "GET", "-f", "ref=main"],
            "GET",
            "repos/o/r/contents/x",
        ),
        (
            ["gh", "api", "repos/o/r/pulls/1/reviews", "-f", "event=APPROVE"],
            "POST",
            "repos/o/r/pulls/1/reviews",
        ),
        (["gh", "api", "graphql", "-f", "query=x"], "POST", "graphql"),
    ],
)
def test_the_method_and_endpoint_of_a_gh_call(cmd, method, endpoint):
    assert github._method(cmd) == method
    assert github._endpoint(cmd) == endpoint


def test_call_timing_records_each_call_slowest_first(mocker):
    # Start and end of each call, then call_timing's own reading.
    ticks = [0.0, 0.5, 1.0, 3.0, 4.0, 5.0]
    mocker.patch.object(
        github.time, "monotonic", side_effect=lambda: ticks.pop(0) if ticks else 6.0
    )
    answers = iter(
        [
            mocker.Mock(returncode=0, stdout="[]", stderr=""),
            mocker.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"),
            mocker.Mock(returncode=0, stdout="{}", stderr=""),
        ]
    )
    mocker.patch.object(
        github.subprocess, "run", side_effect=lambda *a, **k: next(answers)
    )
    mocker.patch.object(github, "_STARTED", 0.0)
    github.reset_call_counts()
    github._run(["gh", "api", "repos/o/r/pulls/1"], capture_output=True, text=True)
    github._run(
        ["gh", "api", "repos/o/r/pulls/1/files"], capture_output=True, text=True
    )
    github._run(
        ["gh", "api", "graphql", "-f", "query=x"], capture_output=True, text=True
    )
    timing = github.call_timing(slowest=2)
    github.reset_call_counts()
    assert timing["calls"] == {"rest": 2, "search": 0, "graphql": 1}
    assert timing["ms"] == {"rest": 2500, "search": 0, "graphql": 1000}
    assert timing["slowest"] == [
        {
            "call": "GET repos/*/*/pulls/*/files",
            "kind": "rest",
            "status": "404",
            "ms": 2000,
        },
        {"call": "POST graphql", "kind": "graphql", "status": "ok", "ms": 1000},
    ]
    assert timing["process_ms"] == 6000
    assert github.call_timing()["slowest"] == []  # reset forgets them too


def test_a_timed_out_call_is_recorded_as_a_timeout(mocker):
    mocker.patch.object(
        github.subprocess,
        "run",
        side_effect=github.subprocess.TimeoutExpired(cmd="gh", timeout=60),
    )
    github.reset_call_counts()
    with pytest.raises(github.GitHubError):
        github._run(["gh", "api", "repos/o/r"], capture_output=True, text=True)
    (slow,) = github.call_timing()["slowest"]
    github.reset_call_counts()
    assert slow["status"] == "timeout" and slow["call"] == "GET repos/*/*"


def test_the_result_line_comes_with_a_call_timing_line(mocker, monkeypatch, capsys):
    _patch_event(mocker).return_value = 7
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    monkeypatch.setenv("AIGATE_RESULT_JSON", "true")
    cli.main(["gate"])
    records = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{")
    ]
    timing = [r for r in records if r.get("event") == cli.CALL_TIMING_EVENT]
    assert len(timing) == 1 and timing[0]["pr"] == 1
    assert set(timing[0]) >= {"calls", "ms", "slowest", "process_ms"}


def test_no_call_timing_line_unless_the_result_line_is_asked_for(mocker, capsys):
    _patch_event(mocker).return_value = 7
    mocker.patch.object(github, "read_config_text", return_value=None)
    mocker.patch.object(github, "signals_for", return_value=[])
    cli.main(["gate"])
    assert cli.CALL_TIMING_EVENT not in capsys.readouterr().out


@pytest.mark.parametrize(
    "path, template",
    [
        ("repos/acme/merge/pulls/42", "repos/*/*/pulls/*"),
        ("repos/users/status/commits/files/status", "repos/*/*/commits/*/status"),
        ("orgs/users/teams/members/members", "orgs/*/teams/*/members"),
        ("repos/o/r/git/ref/heads/merge/status", "repos/*/*/git/ref/*"),
        ("repos/o/r/actions/runs/99/rerun", "repos/*/*/actions/runs/*/rerun"),
    ],
)
def test_an_identifier_is_masked_even_when_it_reads_like_a_word(path, template):
    assert github.path_template(path) == template


def test_totals_stay_exact_past_the_kept_slowest_calls(mocker):
    mocker.patch.object(
        github.subprocess,
        "run",
        return_value=mocker.Mock(returncode=0, stdout="[]", stderr=""),
    )
    ticks = iter(range(10**6))
    mocker.patch.object(github.time, "monotonic", side_effect=lambda: next(ticks))
    github.reset_call_counts()
    for _ in range(github._SLOWEST_KEPT * 3):
        github._run(["gh", "api", "repos/o/r"], capture_output=True, text=True)
    timing = github.call_timing(slowest=2)
    github.reset_call_counts()
    calls = github._SLOWEST_KEPT * 3
    assert timing["calls"]["rest"] == calls
    assert timing["ms"]["rest"] == calls * 1000  # one tick a call, exact
    assert len(timing["slowest"]) == 2


def test_a_failure_to_record_never_fails_the_call(mocker):
    proc = mocker.Mock(returncode=0, stdout="[]", stderr="")
    mocker.patch.object(github.subprocess, "run", return_value=proc)
    mocker.patch.object(github, "path_template", side_effect=RuntimeError("boom"))
    github.reset_call_counts()
    assert (
        github._run(["gh", "api", "repos/o/r"], capture_output=True, text=True) is proc
    )
    assert github.call_timing()["calls"]["rest"] == 1
    assert github.call_timing()["ms"]["rest"] >= 0  # still counted in the total
    github.reset_call_counts()


# --- what a red run says where people look -----------------------------------


def test_a_red_verdict_puts_its_reason_and_first_step_on_the_job_page():
    decision = cli.Decision(
        outcome="failure",
        title="AI review findings not accepted",
        summary="- 50% of it\n\n**What to do:**\n- Fix the findings and push.\n- Or not.",
    )
    assert cli._error_annotation(decision) == (
        "::error title=ai-review-gate::AI review findings not accepted. "
        "Fix the findings and push."
    )


def test_an_annotation_is_escaped_and_works_without_steps():
    decision = cli.Decision(outcome="failure", title="100%\nred", summary="")
    assert (
        cli._error_annotation(decision) == "::error title=ai-review-gate::100%25%0Ared"
    )


def test_the_comment_names_its_attempt_and_commit(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    stamp = cli._evaluated_stamp("e5c1591cdaafb75aa0a7b0c5408923e5ee1abf8b")
    assert stamp.startswith("Attempt 3 · evaluated ") and stamp.endswith(
        "UTC on `e5c1591c`"
    )
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT")
    assert cli._evaluated_stamp("e5c1591c") == ""


def test_gate_external_id_binds_pr_base_and_head():
    base = "a" * 40
    head = "b" * 40
    ext = github.gate_external_id(7, base, head)
    assert ext == f"v1:pr=7:b={'a' * 16}:h={'b' * 16}"
    big = github.gate_external_id(9_999_999, base, head)
    assert big is not None and len(big) <= 100
    assert github.gate_external_id(7, None, head) is None
    assert github.gate_external_id(7, "short", head) is None


def test_unchanged_run_refuses_reuse_when_external_id_differs(monkeypatch):
    head = "b" * 40
    ext1 = f"v1:pr=7:base={'a' * 40}:head={head}"
    ext2 = f"v1:pr=7:base={'c' * 40}:head={head}"
    monkeypatch.setenv(
        "AIGATE_UNCHANGED_CHECK_RUN",
        json.dumps(
            {
                "id": 99,
                "head_sha": head,
                "status": "completed",
                "conclusion": "success",
                "title": "AI review passed",
                "summary": "Clean review from: Cursor Bugbot.",
                "external_id": ext1,
            }
        ),
    )
    assert (
        cli._unchanged_run(
            head,
            "success",
            "AI review passed",
            "Clean review from: Cursor Bugbot.",
            external_id=ext1,
        )
        == 99
    )
    assert (
        cli._unchanged_run(
            head,
            "success",
            "AI review passed",
            "Clean review from: Cursor Bugbot.",
            external_id=ext2,
        )
        is None
    )


def test_still_the_same_catches_base_sha_drift(mocker):
    head = "b" * 40
    pull = github.PullRef(3, head, "main", diff_base_sha="a" * 40)
    states = [
        {
            "state": "open",
            "head": {"sha": head},
            "base": {
                "ref": "feature-1",
                "sha": "a" * 40,
                "repo": {"default_branch": "main"},
            },
            "stack": {"base": {"ref": "main"}},
        },
        {
            "state": "open",
            "head": {"sha": head},
            "base": {
                "ref": "feature-1",
                "sha": "d" * 40,
                "repo": {"default_branch": "main"},
            },
            "stack": {"base": {"ref": "main"}},
        },
    ]
    mocker.patch.object(
        github, "pull_detail", side_effect=lambda slug, n: states.pop(0)
    )
    mocker.patch.object(github, "last_base_change", return_value=None)
    before = cli._pull_identity("o/r", pull)
    assert cli._still_the_same("o/r", pull, before) == "base_sha moved"


def test_still_the_same_catches_stale_event_diff_base_sha(mocker):
    head = "b" * 40
    # Event carried an older base SHA than live GitHub.
    pull = github.PullRef(3, head, "main", diff_base_sha="a" * 40)
    live = {
        "state": "open",
        "head": {"sha": head},
        "base": {
            "ref": "main",
            "sha": "e" * 40,
            "repo": {"default_branch": "main"},
        },
    }
    mocker.patch.object(github, "pull_detail", return_value=live)
    mocker.patch.object(github, "last_base_change", return_value=None)
    before = cli._pull_identity("o/r", pull)
    assert cli._still_the_same("o/r", pull, before) == "base_sha moved"


def test_pull_identity_prefers_live_merge_base_over_stale_base_sha(mocker):
    head = "b" * 40
    stale_base = "a" * 40
    real_mb = "f" * 40
    pull = github.PullRef(
        3, head, "main", diff_base_sha=real_mb, diff_base_ref="feat/a"
    )
    live = {
        "state": "open",
        "head": {"sha": head},
        "base": {
            "ref": "feat/a",
            "sha": stale_base,
            "repo": {"default_branch": "main"},
        },
        "stack": {"base": {"ref": "main"}},
    }
    mocker.patch.object(github, "pull_detail", return_value=live)
    mocker.patch.object(github, "last_base_change", return_value=None)
    mocker.patch.object(github, "merge_base_sha", return_value=real_mb)
    ident = cli._pull_identity("o/r", pull)
    assert ident is not None and ident["merge_base_sha"] == real_mb
    assert ident["diff_base_sha"] == stale_base
    # Unchanged merge-base passes _still_the_same even when pull.base.sha differs.
    assert cli._still_the_same("o/r", pull, ident) is None


# --- codeowners: require_human (opt-in; default off) ---------------------------

_CODEOWNERS_ON = "codeowners:\n  mode: require_human\n"
_TEAM_OWNED = "/db/migrations/ @runreveal/engineering\n"


def _clean_signals(mocker):
    mocker.patch.object(github, "signals_for", return_value=_bugbot(SUCCESS))


def test_codeowners_mode_off_stays_green_without_reading_codeowners(mocker):
    # Default: a clean AI review is green, and CODEOWNERS is not consulted
    # just to decide that.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=None)
    _clean_signals(mocker)
    mocker.patch.object(
        github, "read_codeowners", side_effect=AssertionError("codeowners read")
    )
    mocker.patch.object(github, "changed_paths", side_effect=AssertionError("paths"))
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_require_human_withholds_green_on_a_team_owned_path(mocker):
    # The gate still posts its verdict, but not as a green approval, and it
    # does not need to resolve the team to know the path is covered.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    teams = mocker.patch.object(
        github, "team_members", side_effect=AssertionError("team lookup")
    )
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[3] == "completed"
    assert post.call_args.args[4] == "failure"
    assert post.call_args.args[5] == "Code owner review required"
    summary = post.call_args.args[6]
    assert "db/migrations/001.sql" in summary
    assert "@runreveal/engineering" in summary
    assert "write access" in summary
    assert "Code owner review required" in _gate_comment()
    teams.assert_not_called()


def test_require_human_withholds_a_root_path_owned_only_by_double_star(mocker):
    # ``**/logs/`` is the only rule. Compiling ``**/`` as ``.*/`` misses
    # ``logs/foo``, covered_paths stays empty, and a clean review stays green.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value="**/logs/ @org/eng\n")
    mocker.patch.object(github, "changed_paths", return_value=["logs/foo"])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] == "failure"
    assert post.call_args.args[5] == "Code owner review required"
    assert "logs/foo" in post.call_args.args[6]


def test_a_truncated_file_list_is_not_a_retry(mocker):
    # Past GitHub's file-list cap the answer does not change on a re-run.
    # A retry would land in the approver's dead-letter queue and the
    # message would tell the author to re-run.
    _patch_event(mocker)
    _clean_signals(mocker)
    mocker.patch.object(
        github,
        "changed_paths",
        side_effect=github.GitHubRefusalError("3000+ files, failing closed"),
    )
    pull = github.PullRef(1, "abc", "main", OPENED)
    decision = cli.evaluate("o/r", pull, "cursor[bot]", gate_text=_CODEOWNERS_ON)
    assert decision.outcome == FAILURE
    assert decision.transient is False
    assert decision.rerun_helps is False
    assert decision.codeowners_hold is False
    assert "write access" in decision.summary
    assert "re-run" in decision.summary.lower()


def test_require_human_does_not_withhold_for_a_gitlab_section_default(mocker):
    # ``[Documentation] @docs-team`` is not a GitHub section. The ownerless
    # ``*.md`` is the last match, so README.md is not covered.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(
        github,
        "read_codeowners",
        return_value="[Documentation] @docs-team\n*.md\n",
    )
    mocker.patch.object(github, "changed_paths", return_value=["README.md"])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_require_human_withholds_a_path_whose_only_rule_escapes_a_space(mocker):
    # ``docs/My\ File.md`` is the only rule. Splitting on that space drops the
    # pattern, covered_paths stays empty, and a clean review stays green.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(
        github, "read_codeowners", return_value="docs/My\\ File.md @alice\n"
    )
    mocker.patch.object(github, "changed_paths", return_value=["docs/My File.md"])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] == "failure"
    assert post.call_args.args[5] == "Code owner review required"
    assert "docs/My File.md" in post.call_args.args[6]


def test_the_codeowners_withhold_is_not_retryable(mocker):
    # Polling would re-evaluate every covered pull request until the
    # workflow times out. The run goes red now. A later approval turns the
    # gate green when the job runs again (the approver App re-runs a
    # same-repo pull request; a fork needs a manual re-run).
    _patch_event(mocker)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    pull = github.PullRef(1, "abc", "main", OPENED)
    decision = cli.evaluate("o/r", pull, "cursor[bot]", gate_text=_CODEOWNERS_ON)
    assert decision.outcome == FAILURE
    assert decision.retryable is False
    assert decision.codeowners_hold is True
    assert decision.title == "Code owner review required"


def test_require_human_stays_green_when_no_changed_path_is_owned(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["README.md"])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_require_human_stays_green_when_the_repo_has_no_codeowners_file(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=None)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_an_ownerless_later_rule_does_not_withhold(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(
        github,
        "read_codeowners",
        return_value="* @runreveal/engineering\ndocs/guide.md\n",
    )
    mocker.patch.object(github, "changed_paths", return_value=["docs/guide.md"])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"


def test_a_write_approval_on_the_head_greens_a_covered_change(mocker):
    # Any non-author with write access, not a proven team member. The team
    # is never resolved.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    owners = mocker.patch.object(
        github, "read_codeowners", side_effect=AssertionError("codeowners read")
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    teams = mocker.patch.object(
        github, "team_members", side_effect=AssertionError("team lookup")
    )
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[4] == "success"
    assert post.call_args.args[5] == "AI review passed"
    owners.assert_not_called()
    teams.assert_not_called()


def test_a_human_approval_greens_a_covered_change_when_the_ai_review_is_red(mocker):
    # Hard constraint: a qualifying approval of this head greens the gate
    # whatever else is true, including an unread CODEOWNERS file.
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(
        github, "read_codeowners", side_effect=AssertionError("codeowners read")
    )
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 0
    assert post.call_args.args[5] == "Human approval in place of AI review"


def test_the_authors_approval_does_not_clear_a_covered_change(mocker):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("author")])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[5] == "Code owner review required"


def test_a_stale_or_unprivileged_approval_does_not_clear_a_covered_change(
    mocker,
):
    post = _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    mocker.patch.object(
        github, "pull_reviews", return_value=[_approval("reviewer", sha="old")]
    )
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[4] == "failure"
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    mocker.patch.object(github, "repo_role", return_value="read")
    assert cli.main(["gate"]) == 1
    mocker.patch.object(
        github, "pull_reviews", return_value=[_approval("reviewer", kind="Bot")]
    )
    mocker.patch.object(github, "repo_role", return_value="write")
    assert cli.main(["gate"]) == 1


def test_an_unreadable_codeowners_file_fails_closed_without_a_human(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "read_config_text", return_value=_CODEOWNERS_ON)
    _clean_signals(mocker)
    mocker.patch.object(
        github, "read_codeowners", side_effect=github.GitHubError("boom")
    )
    mocker.patch.object(github, "changed_paths", return_value=["a.py"])
    assert cli.main(["gate"]) == 1
    assert "could not read CODEOWNERS" in _gate_comment()


def _author_only_threads() -> dict:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {"login": "author"},
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [],
                    },
                }
            }
        }
    }


def test_require_human_withholds_a_covered_doc_a_policy_would_pass(mocker):
    # policy: {} does not demand a person for a markdown file. The codeowners
    # option still does, when that file has an owner.
    post = _patch_event(mocker)
    mocker.patch.object(
        github,
        "read_config_text",
        return_value="codeowners:\n  mode: require_human\npolicy: {}\n",
    )
    mocker.patch.object(github, "review_threads", return_value=_author_only_threads())
    _clean_signals(mocker)
    mocker.patch.object(
        github, "read_codeowners", return_value="docs/ @runreveal/engineering\n"
    )
    mocker.patch.object(github, "changed_paths", return_value=["docs/guide.md"])
    assert cli.main(["gate"]) == 1
    assert post.call_args.args[5] == "Code owner review required"


def test_codeowners_mode_does_not_skip_a_named_policy_reviewer(mocker):
    # A write approval that is not the named reviewer still leaves the
    # policy red. Codeowners mode must not turn that green.
    _patch_event(mocker)
    mocker.patch.object(
        github,
        "read_config_text",
        return_value=(
            "codeowners:\n  mode: require_human\n"
            "policy:\n"
            "  escalation_paths:\n"
            "    - paths: ['src/payments/**']\n"
            "      reviewers: '@example-org/payments-owners'\n"
        ),
    )
    mocker.patch.object(github, "review_threads", return_value=_author_only_threads())
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value="* @example-org/eng\n")
    mocker.patch.object(
        github, "changed_paths", return_value=["src/payments/charge.py"]
    )
    mocker.patch.object(github, "team_members", return_value=frozenset({"dave"}))
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    assert cli.main(["gate"]) == 1
    assert "@example-org/payments-owners" in _gate_comment()
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("dave")])
    assert cli.main(["gate"]) == 0


def test_require_human_withholds_for_the_approver_when_nobody_has_approved(mocker):
    # The approver calls evaluate(human_fallback=False). A covered change
    # with no human approval must not come back green, or the bot would
    # approve it.
    _patch_event(mocker)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    pull = github.PullRef(1, "abc", "main", OPENED)
    decision = cli.evaluate(
        "o/r",
        pull,
        "cursor[bot]",
        human_fallback=False,
        gate_text=_CODEOWNERS_ON,
    )
    assert decision.outcome == FAILURE
    assert decision.title == "Code owner review required"


def test_a_human_approval_does_not_green_evaluate_with_the_fallback_off(mocker):
    # The approver calls evaluate(human_fallback=False). A qualifying
    # approval must not clear the withhold: the bot would turn that one
    # approval into a second APPROVE. The gate itself still goes green;
    # that is test_a_write_approval_on_the_head_greens_a_covered_change.
    _patch_event(mocker)
    _clean_signals(mocker)
    mocker.patch.object(github, "read_codeowners", return_value=_TEAM_OWNED)
    mocker.patch.object(github, "changed_paths", return_value=["db/migrations/001.sql"])
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    pull = github.PullRef(1, "abc", "main", OPENED)
    decision = cli.evaluate(
        "o/r",
        pull,
        "cursor[bot]",
        human_fallback=False,
        gate_text=_CODEOWNERS_ON,
    )
    assert decision.outcome == FAILURE
    assert decision.title == "Code owner review required"
    assert decision.codeowners_hold is True


def test_codeowners_mode_does_not_green_a_red_review_when_fallback_is_off(mocker):
    _patch_event(mocker)
    mocker.patch.object(github, "signals_for", return_value=_bugbot(FAILURE))
    mocker.patch.object(
        github, "read_codeowners", side_effect=AssertionError("codeowners read")
    )
    mocker.patch.object(github, "pull_reviews", return_value=[_approval("reviewer")])
    pull = github.PullRef(1, "abc", "main", OPENED)
    decision = cli.evaluate(
        "o/r",
        pull,
        "cursor[bot]",
        human_fallback=False,
        gate_text=_CODEOWNERS_ON,
    )
    assert decision.outcome == FAILURE
    assert decision.title == "AI review not clean"
