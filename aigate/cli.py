"""Command line entry points for the AI review gate.

``gate``      evaluate the gate for the triggering pull request; exit 0 if green,
              1 otherwise. ``gate --shadow`` posts the same verdict as a neutral
              ``ai-review-gate (shadow)`` check and always exits 0.
``identify``  print the app behind each check run on a pull request, to confirm
              a reviewer's real ``app_slug``.
``observe``   print what the gate would decide for a pull request. Posts
              nothing and always exits 0.

All modes decide through ``evaluate``. ``gate`` (enforcing) also waits for the
reviewer, handles drafts and takes the strictest verdict across every open pull
request on the head commit; shadow and observe evaluate once.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from . import carry, codeowners, escalation, github, reviewers, threads
from .gate import (
    BUGBOT_RERUN_COMMENT,
    FAILURE,
    FIX_FINDINGS_STEP,
    PENDING,
    SUCCESS,
    UNKNOWN_WORDING_EVENT,
    Decision,
    Outcome,
    Signal,
    bugbot_result,
    decide,
    is_no_review,
    is_reviewer_run,
    unknown_result_lines,
)
from .gateconfig import (
    CODEOWNERS_REQUIRE_HUMAN,
    GATE_CONFIG_PATH,
    codeowners_mode,
    load_gate_config,
)
from .ledger import dispose
from .policy import GatePolicy, PolicyError
from .render import safe_inline
from .reviewers import ConfigError
from .tiers import classify

# The bot login that posts Bugbot findings as review threads (not the check-run
# app_slug). REST reports ``cursor[bot]`` and GraphQL reports ``cursor``;
# threads.parse_review_threads ignores the ``[bot]`` suffix, so either matches.
DEFAULT_REVIEWER_LOGIN = "cursor[bot]"

# The check-run repositories make required. The gate posts it itself, rather
# than relying on the job status, so the verdict lands on the head SHA and can
# turn green once the review arrives. Needs ``checks: write``.
CHECK_RUN_NAME = "ai-review-gate"

# Hidden marker for the single PR comment the gate edits in place on each
# re-evaluation.
GATE_COMMENT_MARKER = "<!-- ai-gate:required-reason -->"


# Shadow mode concludes ``neutral``, which GitHub counts as passing a required
# check. It must use a different name, or a pull request could switch its
# caller to shadow mode and satisfy a required ``ai-review-gate``.
SHADOW_CHECK_RUN_NAME = "ai-review-gate (shadow)"

# Gate outcome -> check-run (status, conclusion). PENDING stays in_progress so a
# required check reads "not satisfied yet"; only SUCCESS is green.
_CHECK_STATE = {
    SUCCESS: ("completed", "success"),
    FAILURE: ("completed", "failure"),
    PENDING: ("in_progress", None),
}


def _annotation_text(text: str) -> str:
    # Workflow-command escaping for an annotation's message.
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _error_annotation(decision: Decision) -> str:
    """One ``::error`` line: the verdict's title and its first step to take."""
    steps = decision.summary.split("**What to do:**", 1)
    first = next(
        (
            line.strip()[2:]
            for line in (steps[1] if len(steps) == 2 else "").splitlines()
            if line.strip().startswith("- ")
        ),
        "",
    )
    message = f"{decision.title}. {first}" if first else decision.title
    return f"::error title={CHECK_RUN_NAME}::{_annotation_text(message)}"


def _evaluated_stamp(head_sha: str) -> str:
    """Which run a comment describes: its attempt, time and commit.

    Empty outside Actions (no run attempt to name).
    """
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "").strip()
    if not attempt.isdigit():
        return ""
    when = datetime.now(UTC).strftime("%H:%M UTC")
    return f"Attempt {attempt} · evaluated {when} on `{head_sha[:8]}`"


def _step_summary(text: str) -> None:
    # Surface the decision on the workflow run's summary page when in Actions.
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass


# How the verdict text tells someone to get a fresh evaluation. The default
# suits the gate run as a workflow; a caller that evaluates the gate some other
# way (``AIGATE_RERUN_INSTRUCTION``, e.g. "comment `/ai-gate check`") says
# its own thing instead.
_DEFAULT_RERUN = "re-run the gate"


def _rerun(default: str = _DEFAULT_RERUN, *, capital: bool = False) -> str:
    text = os.environ.get("AIGATE_RERUN_INSTRUCTION", "").strip() or default
    return text[:1].upper() + text[1:] if capital else text


def _transient_step() -> str:
    """Next step when a GitHub read failed: not the author's fault, usually transient."""
    return (
        f"This is a GitHub API or permissions problem, not your change. "
        f"{_rerun(capital=True)}; if it keeps failing, ask a repository "
        f"administrator."
    )


# The title of every verdict the gate could not reach (``_failed``).
COULD_NOT_DECIDE_TITLE = "AI review gate could not decide"


def _failed(msg: str, step: str | None = None, *, rerun_helps: bool = True) -> Decision:
    return Decision(
        outcome=FAILURE,
        title=COULD_NOT_DECIDE_TITLE,
        summary=f"- ai-gate: {msg}\n\n**What to do:**\n- {step or _transient_step()}",
        transient=step is None,
        rerun_helps=rerun_helps,
    )


def _shared_head_undecided(exc: github.GitHubError) -> Decision:
    """A shared-commit check that cannot be finished is a withhold, not a retry.

    The worker retries a transient failure until it lands in the dead-letter
    queue. Too many pull requests containing the commit, or a candidate list
    the gate will not finish reading, returns the same answer each time. A
    failed read stays a ``GitHubError`` and is retried; only a
    ``GitHubRefusalError`` reaches here.
    """
    return _failed(
        f"could not check that the AI review is for this pull request — {exc}",
        "The approver will not retry this. Push a new commit here (an empty "
        "commit is enough) so the reviewer reviews this pull request's own "
        "head, then run the gate again (closing other pull requests alone "
        "does not clear this because commit search still lists closed ones). "
        "Or ask someone with write access (not the author) to approve this "
        "commit.",
        rerun_helps=False,
    )


# Base permissions whose approval can stand in for the AI review. GitHub folds
# maintain and custom roles into a base role; read and triage cannot merge, so
# they do not count.
HUMAN_FALLBACK_ROLES = frozenset({"admin", "write"})
# Roles (``role_name``) whose reply-and-resolve accepts a reviewer finding.
MAINTAINER_ROLES = frozenset({"admin", "maintain"})


def _can_write(slug: str, login: str) -> bool:
    """Return True if ``login`` has write access; an unreadable role does not."""
    try:
        return github.repo_role(slug, login) in HUMAN_FALLBACK_ROLES
    except github.GitHubError:
        return False


def _human_fallback_approvers(slug: str, pull: github.PullRef) -> list[str]:
    """Non-author humans with write access whose latest review approves the head.

    Fails closed: an unreadable author means nobody qualifies (else the author's
    own approval could count), an approval from before the base branch last
    changed does not count (retargeting changes the diff without dismissing
    reviews), and an unreadable role does not count. Raises ``GitHubError``
    when the reviews or timeline cannot be read.
    """
    reviews = github.pull_reviews(slug, pull.number)
    try:
        author = github.pull_author(slug, pull.number)
    except github.GitHubError:
        return []
    if not author:
        return []
    candidates = escalation.approving_logins(
        reviews, head_sha=pull.head_sha, pr_author=author
    )
    if not candidates:
        return []
    changed = github.last_base_change(slug, pull.number)
    if changed is not None:
        candidates = escalation.approving_logins(
            reviews, head_sha=pull.head_sha, pr_author=author, not_before=changed
        )
    approvers = []
    for login in candidates:
        try:
            role = github.repo_role(slug, login)
        except github.GitHubError:
            continue
        if role in HUMAN_FALLBACK_ROLES:
            approvers.append(login)
    return approvers


def _findings_left_sentence(decision: Decision) -> str:
    """How many findings an approval is overriding, for the green comment."""
    if decision.findings_outstanding is None:
        if decision.findings_on_head or decision.transient:
            return "The number of open AI review findings could not be determined."
        return "0 AI review findings were left open."
    count = decision.findings_outstanding
    word = "finding was" if count == 1 else "findings were"
    sentence = f"{count} AI review {word} left open"
    if count:
        sentence += " (unresolved, or resolved by someone other than a maintainer)"
    return sentence + "."


def _with_human_fallback(
    slug: str, pull: github.PullRef, decision: Decision
) -> Decision:
    """Green a non-clean AI verdict when a qualifying human approved the head.

    The approval overrides the AI review: open findings, findings a bot
    resolved, and findings resolved without a maintainer's reply do not keep
    the gate red. A read failure keeps the AI verdict.
    """
    try:
        approvers = _human_fallback_approvers(slug, pull)
    except github.GitHubError:
        return decision
    if not approvers:
        return dataclasses.replace(
            decision,
            summary=(
                f"{decision.summary}\n- Finding wrong, or reviewer stuck? Ask a "
                f"human with write access who is not the PR author to approve "
                f"this exact commit, then {_rerun()}. Their approval stands "
                f"in for the AI review (a new push needs a new approval)."
            ),
        )
    names = ", ".join(f"@{login}" for login in sorted(approvers))
    return Decision(
        outcome=SUCCESS,
        title="Human approval in place of AI review",
        summary=(
            f"Approved on the head commit by {names} "
            f"(write access, not the author). "
            f"{_findings_left_sentence(decision)} "
            f"That approval overrides the AI review."
        ),
        via_human_fallback=True,
        findings_outstanding=decision.findings_outstanding,
    )


@dataclass(frozen=True)
class FindingReads:
    """The GitHub reads judging a reviewer's reported findings needs, for one
    repository, so the gate (``gh``) and the approver's proof (its own REST
    client) apply one rule (``judge_reported_findings``).

    A failed read raises ``github.GitHubError``.
    """

    # Every check run on a commit, with summaries (``signals_for`` all_runs).
    history: Callable[[str], list[Signal]]
    # A pull request's raw review-thread payload (``review_threads``).
    review_threads: Callable[[int], dict]
    # A login's built-in role on the repository (``repo_role_name``).
    role_name: Callable[[str], str | None]
    # When a pull request's base last changed (``last_base_change``).
    last_base_change: Callable[[int], str | None]


def _gh_finding_reads(slug: str, number: int) -> FindingReads:
    """``FindingReads`` backed by the gate's ``gh`` reads."""

    def history(sha: str) -> list[Signal]:
        runs = github.signals_for(slug, sha, all_runs=True)
        # A clean re-run hides an unknown run from the latest-only listing,
        # yet that run is what keeps the gate red here: report it too.
        _report_unknown_wordings(slug, number, runs)
        return runs

    return FindingReads(
        history=history,
        review_threads=lambda n: github.review_threads(slug, n),
        role_name=lambda login: github.repo_role_name(slug, login),
        last_base_change=lambda n: github.last_base_change(slug, n),
    )


def _maintainer_accepted(
    slug: str,
    finding: threads.ObservedFinding,
    roles: dict[str, str | None],
    head_sha: str | None = None,
    role_name: Callable[[str], str | None] | None = None,
) -> bool:
    """Return True if a maintainer replied in ``finding``'s thread and resolved it.

    The resolver must have the maintain or admin role (the pull request author
    counts too) and have replied in the thread: a bare resolve says nothing
    about why the finding is wrong. A thread resolved before the code moved
    (outdated) accepted an earlier state and does not count, unless it was
    posted on ``head_sha`` itself (only the base moved: the same code). An
    unreadable role does not count. ``roles`` caches logins already looked up;
    ``role_name`` reads a role (``github.repo_role_name`` by default).
    """
    login = finding.resolved_by_login
    if not finding.is_resolved or not login:
        return False
    if finding.is_outdated and not _on_head(finding, head_sha):
        return False
    if not finding.replied_by(login):
        return False
    key = login.casefold()
    if key not in roles:
        try:
            roles[key] = (
                role_name(login)
                if role_name is not None
                else github.repo_role_name(slug, login)
            )
        except github.GitHubError as exc:
            # Not accepted either way. A 404 or 422 is GitHub's answer (no such
            # collaborator); anything else is a read that failed, which the
            # caller reports as transient so it is retried, not a verdict.
            roles[key] = None if _is_an_answer(exc) else ROLE_UNREADABLE
    return roles[key] in MAINTAINER_ROLES


# ``roles`` value for a resolver whose role read failed (not an answer).
ROLE_UNREADABLE = "\0unreadable"


def _is_an_answer(exc: BaseException) -> bool:
    """Whether a failed GitHub read was an answer (404, 422), not a failure."""
    text = str(exc)
    return any(s in text for s in ("HTTP 404", "Not Found", "HTTP 422"))


# The title of a green that stands on findings a maintainer accepted.
ACCEPTED_TITLE = "AI review findings accepted by a maintainer"


def _accept_step() -> str:
    """How a finding the author thinks is wrong gets accepted."""
    return (
        "A finding you think is wrong: a maintainer of the repository (maintain "
        "or admin role, the author included) replies in its thread with why and "
        f"resolves it, then {_rerun()}."
    )


def _on_head(finding: threads.ObservedFinding, head_sha: str | None) -> bool:
    return bool(head_sha) and finding.commit_oid == str(head_sha).lower()


def _withdrawn_by_reviewer(
    finding: threads.ObservedFinding, head_sha: str | None
) -> bool:
    """Return True if the reviewer App resolved its own finding of an earlier commit.

    Only the App can resolve as itself: ``resolvedBy`` keeps the ``[bot]``
    suffix no person's login can have. A finding on ``head_sha`` itself is
    never withdrawn this way: a re-review of the same code that comes back
    clean does not clear what an earlier run found.
    """
    login = finding.resolved_by_login or ""
    return (
        finding.commit_oid is not None
        and not _on_head(finding, head_sha)
        and login.casefold().endswith("[bot]")
        and threads._same_actor(login, finding.author_login)
    )


# What a Bugbot run found is read from its last result line, matched whole
# (``aigate.gate.bugbot_result``).
# Conclusions a reviewer reports findings with: Bugbot concludes ``neutral``,
# or ``failure`` where it is set to fail on unresolved findings.
_REPORTING = frozenset({"neutral", "failure"})
# GitHub keeps at most this many runs of one check name in a check suite and
# deletes older ones: near the cap, the run that reported findings may be
# gone, so the history cannot be trusted.
RUN_RETENTION_CAP = 1000
RUN_RETENTION_GUARD = RUN_RETENTION_CAP - 50


@dataclass(frozen=True)
class Reported:
    """What a reviewer's runs on one commit said they found.

    ``count`` adds up the new findings the runs' summaries state, including
    ones Bugbot failed to post. ``unposted`` is how many of those never became
    a thread. ``unknown`` is True when a red (``neutral``/``failure``) run's
    summary is in no known wording. ``runs`` is how many runs of the reviewer
    the history holds.
    """

    count: int = 0
    unknown: bool = False
    runs: int = 0
    unposted: int = 0

    @property
    def any(self) -> bool:
        return self.count > 0

    @property
    def near_cap(self) -> bool:
        return self.runs >= RUN_RETENTION_GUARD


def _reported_findings(required: list[str], history: list[Signal]) -> Reported:
    """Read every run of a required reviewer on this commit, whenever it ran:
    before the pull request was opened or the base last changed, it reviewed
    the same code."""
    count, unknown, runs, unposted = 0, False, 0, 0
    for s in history:
        if not any(is_reviewer_run(s, reviewers.REVIEWERS[key]) for key in required):
            continue
        runs += 1
        result = bugbot_result(s.summary)
        # Count a failed post before the conclusion filter. Bugbot's usual
        # conclusions for it are neutral and failure; a success that says the
        # same thing is still a stated count, and dropping it would make that
        # run a silent clean pass.
        if result.kind == "unposted" and (
            s.conclusion in _REPORTING or s.conclusion == SUCCESS
        ):
            count += result.count
            unposted += result.count
            continue
        if s.conclusion not in _REPORTING:
            continue
        if result.kind == "found":
            count += result.count
        elif result.kind == "unknown":
            unknown = True
        # "none" (nothing new), "cancelled", "skipped" and "local" (no review)
        # and "too_large" (reviewed nothing) report no findings.
    return Reported(count, unknown, runs, unposted)


def _history_untrusted(reported: Reported) -> Decision:
    if reported.near_cap:
        why = (
            f"the reviewer has {reported.runs} runs on this commit, near the "
            f"{RUN_RETENTION_CAP} GitHub keeps per check: older runs, possibly "
            "the one that reported findings, may be gone"
        )
    else:
        why = (
            "a run of the reviewer on this commit ended red with a summary in a "
            "wording the gate does not know, so it cannot tell what it found"
        )
    return Decision(
        outcome=FAILURE,
        title="AI review history cannot be trusted",
        summary=(
            f"- {why[:1].upper()}{why[1:]}.\n\n**What to do:**\n- Push a "
            "commit: the reviewer reviews it fresh."
        ),
        findings_on_head=True,
    )


def _unposted_reason(reported: Reported, *, on_head: int = 0) -> str:
    """Why findings Bugbot failed to post are still open.

    ``count`` includes posted findings too. Name those only when fewer of
    their threads remain than were posted (``on_head < posted``). A thread
    count that covers ``count`` still leaves the unposted ones, which have
    no thread a maintainer can accept.
    """
    n = reported.unposted
    if n == 1:
        failed = "Bugbot found 1 issue on this commit but failed to post it"
    else:
        failed = f"Bugbot found {n} issues on this commit but failed to post them"
    posted = reported.count - n
    if posted > 0 and on_head < posted:
        if posted == 1:
            return (
                f"{failed}, and reported 1 other finding whose comment thread "
                "is not on the current code (deleted, or posted elsewhere)"
            )
        return (
            f"{failed}, and reported {posted} other findings whose comment "
            "threads are not on the current code (deleted, or posted elsewhere)"
        )
    if on_head > 0:
        cover = "it" if n == 1 else "them"
        return (
            f"{failed}, and accepting the threads on this commit does not "
            f"cover {cover}"
        )
    return f"{failed}, so there is no comment thread to resolve"


def _missing_findings(
    findings: list[threads.ObservedFinding], head_sha: str, reported: Reported
) -> str | None:
    """Why the reviewer's threads cannot show that every finding it reported on
    this commit was dealt with, or ``None``.

    Anyone with write access can delete a comment, and a deleted finding has no
    thread to judge. Posted findings are compared with the threads still on
    this commit. Unposted findings have no thread, so they stay missing even
    when the threads that were posted are all still here: ``None`` would let
    accepting those threads green the gate and drop the unposted count.
    """
    on_head = sum(1 for f in findings if _on_head(f, head_sha))
    if reported.unposted:
        return _unposted_reason(reported, on_head=on_head)
    if on_head < reported.count:
        return (
            f"the reviewer reported {reported.count} finding(s) on this commit but "
            f"only {on_head} of its threads are left (deleted, or posted elsewhere)"
        )
    return None


def _clear_word(reported: Reported) -> str:
    """Pronoun for one unposted issue, or for a set of findings."""
    if reported.unposted == 1 and reported.count == reported.unposted:
        return "it"
    return "them"


def _missing_decision(reason: str, *, clear: str = "them") -> Decision:
    return Decision(
        outcome=FAILURE,
        title="AI review findings cannot be found",
        summary=(
            f"- {reason[:1].upper()}{reason[1:]}. A later clean run on the same "
            f"commit does not clear {clear}.\n\n**What to do:**\n- Push a fix: the "
            "reviewer re-reviews the new commit."
        ),
        findings_on_head=True,
    )


def _with_accepted_findings(
    slug: str,
    pull: github.PullRef,
    decision: Decision,
    reviewer_login: str,
    policy: GatePolicy | None,
    reported: Reported | None = None,
    snapshot: dict | None = None,
    reads: FindingReads | None = None,
) -> Decision:
    """Judge the reviewer's findings on this commit by who resolved them.

    Runs when a required reviewer reported findings on the head commit: as the
    latest result (``findings_only``), or in an earlier run on the same commit
    that a later clean run followed. A re-run without a push is the same code,
    so the findings stand until each is accepted; a new push starts fresh.

    Without a policy, every open thread keeps the gate red, and every thread
    resolved on the current code must be a maintainer's reply-and-resolve
    (``_maintainer_accepted``). Under a policy the ledger in ``_enforce``
    judges the resolutions, so a reported-findings FAILURE with no open thread
    is handed to it. Read failures keep the decision red. ``reads`` are the
    gate's ``gh`` reads unless given.
    """
    reads = reads or _gh_finding_reads(slug, pull.number)
    sticky = decision.outcome == SUCCESS
    try:
        data = reads.review_threads(pull.number)
    except github.GitHubError as exc:
        return _failed(f"could not read the AI reviewer's findings — {exc}")
    if threads.has_more_threads(data):
        return _failed(
            f"pull request #{pull.number} has more than "
            f"{github.MAX_REVIEW_THREADS} review threads; "
            "refusing to judge a truncated list.",
            rerun_helps=False,
        )
    if snapshot is not None:
        snapshot["threads"] = data
    _, findings = threads.parse_review_threads(data, reviewer_login)
    reported = reported or Reported()
    head = pull.head_sha
    # Open on the current code. A thread an earlier commit's review left open
    # and that has since gone outdated does not block: a new head starts
    # fresh, and its own review says whether the problem is still there.
    open_ = [
        f
        for f in findings
        if not f.is_resolved and (not f.is_outdated or _on_head(f, head))
    ]
    # Resolved on the current code; on this commit itself, outdated too (only
    # the base moved), so retargeting cannot take a finding out of judging.
    # A finding of an earlier commit that the reviewer itself resolved is
    # withdrawn: a new push starts fresh, and the reviewer judged it fixed.
    current = [
        f
        for f in findings
        if f.is_resolved
        and (not f.is_outdated or _on_head(f, head))
        and not _withdrawn_by_reviewer(f, head)
    ]
    if reported.unknown or reported.near_cap:
        # Cannot tell what was reported: never green from here.
        return decision if not sticky else _history_untrusted(reported)
    posted_here = any(_on_head(f, head) for f in findings)
    if reported.unposted and not posted_here:
        # The count is real and no thread was posted, so a maintainer cannot
        # accept it. A later clean run of this commit does not clear it: the
        # code has not changed, and Bugbot may not find the same issue again.
        return _missing_decision(
            _unposted_reason(reported), clear=_clear_word(reported)
        )
    if not reported.count and not posted_here:
        # The run ended neutral/failure without saying it found anything and
        # left no thread on this commit: an error or timeout, not findings.
        # A later clean run stands; the reviewer's own red stays red (threads
        # of earlier commits cannot green it).
        return (
            decision
            if sticky
            else dataclasses.replace(decision, findings_outstanding=len(open_))
        )

    # Checked before anything goes green: a deleted finding cannot be judged,
    # and an unposted finding never can (it has no thread).
    missing = _missing_findings(findings, pull.head_sha, reported)
    if sticky and not open_ and not current:
        # Findings were reported on this very commit, yet none of the
        # reviewer's threads is left on it: deleted (anyone with write access
        # can delete a comment) or moved. Nothing shows they were accepted.
        # An unposted count is named on its own: the generic sentence would
        # hide it behind "threads were deleted".
        if reported.unposted:
            return _missing_decision(
                missing or _unposted_reason(reported), clear=_clear_word(reported)
            )
        return _missing_decision(
            "the reviewer reported findings on this commit in an earlier run, "
            "but none of its comment threads is on the current code (deleted, "
            "or the code moved)"
        )

    if policy is not None:
        if missing and (sticky or (not open_ and current)):
            return _missing_decision(missing, clear=_clear_word(reported))
        if sticky or open_ or not current:
            # Sticky: _enforce runs the ledger on a SUCCESS anyway. Otherwise
            # the reported-findings verdict stands until nothing is open and
            # something on the current code shows how they were resolved.
            # Open threads are what a human approval would be overriding here;
            # the policy, not this count, judges resolved ones.
            return dataclasses.replace(
                decision, findings_outstanding=None if missing else len(open_)
            )
        return Decision(
            outcome=SUCCESS,
            title="AI review findings resolved",
            summary=(
                "The reviewer reported findings on this commit; none is open. "
                "The escalation policy decides how they were resolved."
            ),
            accepted_by=_resolvers(current),
            findings_outstanding=0,
        )

    if not sticky and not open_ and not current:
        # Nothing on the current code to judge: keep the reviewer's verdict.
        # When threads were reported and deleted (missing), leave the count
        # unset so a fallback comment does not claim 0 findings were left open.
        # Unposted findings are not that verdict's "fix the findings" case:
        # there is no thread, and the count could not be matched to one.
        if reported.unposted and missing:
            return _missing_decision(missing, clear=_clear_word(reported))
        return (
            decision
            if missing
            else dataclasses.replace(decision, findings_outstanding=0)
        )
    roles: dict[str, str | None] = {}
    not_accepted = [
        f
        for f in current
        if not _maintainer_accepted(slug, f, roles, head, reads.role_name)
    ]
    if not open_ and any(
        roles.get((f.resolved_by_login or "").casefold()) == ROLE_UNREADABLE
        for f in not_accepted
    ):
        # Every finding is resolved, and the one thing between this and a
        # green is a resolver's role GitHub did not return: a failed read,
        # retried, never a verdict that the findings stand.
        return dataclasses.replace(
            _failed("the role of a maintainer who resolved a finding is unreadable"),
            findings_outstanding=None if missing else len(open_) + len(not_accepted),
        )
    if not open_ and not not_accepted:
        if missing:
            return _missing_decision(missing, clear=_clear_word(reported))
        return dataclasses.replace(
            decision,
            outcome=SUCCESS,
            title=ACCEPTED_TITLE,
            summary=(
                f"The reviewer reported findings on this commit. Each of the "
                f"{len(current)} on the current code was answered and resolved "
                f"by a maintainer: "
                + ", ".join(sorted({f"@{f.resolved_by_login}" for f in current}))
                + "."
            ),
            findings_only=False,
            accepted_by=_resolvers(current),
            findings_outstanding=0,
        )

    if not sticky and not not_accepted:
        # Only open findings: the reviewer's own verdict says it best; add how
        # a maintainer can accept one.
        return dataclasses.replace(
            decision,
            summary=decision.summary.replace(
                f"- {FIX_FINDINGS_STEP}",
                f"- {FIX_FINDINGS_STEP}\n- {_accept_step()}",
                1,
            ),
            findings_outstanding=None if missing else len(open_),
        )
    lines: list[str] = []
    if sticky:
        lines.append(
            "- The reviewer reported findings on this commit in an earlier run. "
            "A later clean run on the same commit does not clear them: the code "
            "has not changed."
        )
    else:
        lines.append("- " + decision.summary.splitlines()[0].lstrip("- "))
    lines.extend(_not_accepted_groups(not_accepted, roles, head))
    steps = [
        "Fix the findings and push: the reviewer re-reviews the new commit.",
        _accept_step(),
    ]
    summary = "\n".join([*lines, "", "**What to do:**", *(f"- {x}" for x in steps)])
    return Decision(
        outcome=FAILURE,
        title=(
            "AI review findings not accepted"
            if not open_
            else (decision.title if not sticky else "AI review findings still open")
        ),
        summary=summary,
        findings_on_head=True,
        findings_outstanding=None if missing else len(open_) + len(not_accepted),
    )


# How many findings each group of the not-accepted list names.
NOT_ACCEPTED_SHOWN = 10


def _not_accepted_groups(
    not_accepted: list[threads.ObservedFinding],
    roles: dict[str, str | None],
    head_sha: str | None,
) -> list[str]:
    """The findings not accepted, grouped by why, each group with its next step.

    Display only: the verdict is ``not_accepted`` itself. ``roles`` holds the
    resolvers' roles ``_maintainer_accepted`` read.
    """
    no_reply: list[threads.ObservedFinding] = []
    no_role: list[threads.ObservedFinding] = []
    # A resolver whose role GitHub did not return (a failed read, not an
    # answer): that is no statement about their access, so it is said apart,
    # and the ``ROLE_UNREADABLE`` sentinel itself is never shown.
    unreadable: list[threads.ObservedFinding] = []
    for f in not_accepted:
        if f.resolved_by_login and not f.replied_by(f.resolved_by_login):
            no_reply.append(f)
        elif (
            f.resolved_by_login
            and roles.get(f.resolved_by_login.casefold()) == ROLE_UNREADABLE
        ):
            unreadable.append(f)
        else:
            no_role.append(f)

    def shown(f: threads.ObservedFinding) -> str:
        where = safe_inline(f.path) if f.path else "comment"
        link = f"[{where}]({f.url})" if f.url else where
        if f.commit_oid and head_sha and not _on_head(f, head_sha):
            link += f" (found on `{f.commit_oid[:8]}`, still on the current code)"
        who = f"@{f.resolved_by_login}" if f.resolved_by_login else "someone"
        return f"  - {link}, resolved by {who}"

    def names(group: list[threads.ObservedFinding]) -> str:
        return ", ".join(
            sorted({f"@{f.resolved_by_login}" for f in group if f.resolved_by_login})
        )

    no_role_who = ", ".join(
        sorted(
            {
                f"@{f.resolved_by_login} has "
                f"{roles.get(f.resolved_by_login.casefold()) or 'no'} access"
                for f in no_role
                if f.resolved_by_login
            }
        )
    )
    out: list[str] = []
    for group, label, explanation in (
        (
            no_reply,
            f"Resolved without a reply ({len(no_reply)}).",
            f"A resolve alone does not accept a finding: whoever resolves it "
            f"also replies in the thread with why it is wrong. "
            f"{names(no_reply)}: reply in each thread and resolve it again (a "
            f"maintain or admin role is needed; the author counts).",
        ),
        (
            no_role,
            f"Resolved without the maintain or admin role ({len(no_role)}).",
            f"{no_role_who or 'GitHub does not say who resolved them'}. A "
            f"maintainer (maintain or admin role) replies in the thread and "
            f"resolves it instead.",
        ),
        (
            unreadable,
            f"Resolved, but the resolver's role could not be read ({len(unreadable)}).",
            f"GitHub did not return the repository role of {names(unreadable)} "
            f"just now, so these could not be checked. Nothing needs to change "
            f"in the threads: re-run the gate.",
        ),
    ):
        if not group:
            continue
        out.append(f"- **{label}** {explanation}")
        out.extend(shown(f) for f in group[:NOT_ACCEPTED_SHOWN])
        if len(group) > NOT_ACCEPTED_SHOWN:
            out.append(f"  - …and {len(group) - NOT_ACCEPTED_SHOWN} more")
    return out


def _resolvers(findings: list[threads.ObservedFinding]) -> tuple[str, ...]:
    return tuple(sorted({f.resolved_by_login for f in findings if f.resolved_by_login}))


def _with_open_findings(
    slug: str, pull: github.PullRef, decision: Decision, reviewer_login: str
) -> Decision:
    """List the reviewer's unresolved findings, linked, above "What to do".

    Best effort: a read failure leaves the verdict unchanged. A conclusion-only
    reviewer set (empty ``reviewer_login``) has no findings to list.
    """
    if not reviewer_login:
        return decision
    try:
        data = github.review_threads(slug, pull.number)
    except github.GitHubError:
        return decision
    _, findings = threads.parse_review_threads(data, reviewer_login)
    open_ = [f for f in findings if not f.is_resolved]
    marker = "**What to do:**"
    if not open_:
        if not findings:
            return decision
        # All threads resolved but the check still reports issues: replace the
        # "fix the findings" step rather than contradict it.
        step = (
            "All of the reviewer's comment threads are resolved, but its check on "
            f"this commit still reports issues. Post `{BUGBOT_RERUN_COMMENT}` as a "
            "new top-level PR comment for a fresh review, or push a commit."
        )
        return dataclasses.replace(
            decision, summary=decision.summary.replace(FIX_FINDINGS_STEP, step, 1)
        )
    # The path is the pull request's (a fork's, under pull_request_target):
    # rendered through aigate.render so it cannot close the link or the
    # comment's Markdown.
    shown = [
        (
            f"- [{safe_inline(f.path) if f.path else 'comment'}]({f.url})"
            if f.url
            else f"- {safe_inline(f.path) if f.path else 'comment'}"
        )
        for f in open_[:10]
    ]
    if len(open_) > 10:
        shown.append(f"- …and {len(open_) - 10} more")
    block = "\n".join([f"Unresolved findings ({len(open_)}):", *shown, ""])
    outstanding = decision.findings_outstanding
    if (
        outstanding is None
        and not decision.transient
        and not decision.findings_only
        and not threads.has_more_threads(data)
        and decision.title
        not in (
            "AI review findings cannot be found",
            "AI review history cannot be trusted",
        )
    ):
        current_open = [
            f for f in open_ if not f.is_outdated or _on_head(f, pull.head_sha)
        ]
        if current_open:
            outstanding = len(current_open)
    return dataclasses.replace(
        decision,
        summary=decision.summary.replace(marker, f"{block}\n{marker}", 1),
        findings_outstanding=outstanding,
    )


def _opened_at(slug: str, pull: github.PullRef) -> str:
    """Return when ``pull`` was opened, looking it up if the event lacked it."""
    if pull.created_at:
        return pull.created_at
    opened = (github.pull_detail(slug, pull.number) or {}).get("created_at")
    if not isinstance(opened, str) or not opened:
        raise github.GitHubError(
            f"GitHub did not report when #{pull.number} was opened"
        )
    return opened


def _split_by_opening(
    signals: list[Signal], opened_at: str
) -> tuple[list[Signal], list[Signal]]:
    """Split ``signals`` into runs for this pull request and earlier ones.

    A check run belongs to a commit, not a pull request. A review that started
    before this pull request was opened reviewed another pull request on the
    same commit, possibly against a different base, so it must not count here.
    GitHub's timestamps are all UTC ISO 8601, so they compare as strings.
    """
    current: list[Signal] = []
    earlier: list[Signal] = []
    for s in signals:
        if s.started_at is not None and s.started_at < opened_at:
            earlier.append(s)
        else:
            current.append(s)
    return current, earlier


def _latest_review_started_at(required: list[str], signals: list[Signal]) -> str | None:
    """Latest ``started_at`` among the deciding runs of ``required`` reviewers.

    Returns ``None`` if any required reviewer has no deciding run with a known
    start time (fails closed: no candidate pre-filtering in
    ``other_pulls_containing``).
    """
    starts: list[str] = []
    for key in required:
        rv = reviewers.REVIEWERS[key]
        mine = [s for s in signals if is_reviewer_run(s, rv) and not is_no_review(s)]
        if not mine:
            return None
        latest = max(mine, key=lambda s: s.completed_at or "")
        if not latest.started_at:
            return None
        starts.append(latest.started_at)
    return max(starts) if starts else None


def _log_shared_commit_refusal(
    slug: str, pull: github.PullRef, exc: github.GitHubError
) -> None:
    print(
        json.dumps(
            {
                "event": "shared-commit-refusal",
                "repo": slug,
                "pr": pull.number,
                "head": pull.head_sha[:12],
                "reason": str(exc)[:300],
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )


def _shadow_retarget_carry(
    slug: str,
    pull: github.PullRef,
    required: list[str],
    signals: list[Signal],
    opened_at: str,
) -> None:
    """Log what diff-invariant retarget carry WOULD decide (shadow only)."""
    if not _env_flag("AIGATE_RETARGET_CARRY_SHADOW", default=False):
        return
    try:
        res = carry.retarget_carried_review(
            github.retarget_reads(slug),
            number=pull.number,
            head=pull.head_sha,
            opened_at=opened_at,
            required=required,
            signals=signals,
            current_base_ref=pull.base_ref,
            current_base_sha=pull.diff_base_sha,
        )
    except Exception as exc:  # shadow never alters or fails the gate
        res = carry.RetargetCarryResult(None, False, f"error:{type(exc).__name__}")
    print(
        json.dumps(
            {
                "event": "retarget-carry-shadow",
                "repo": slug,
                "pr": pull.number,
                "head": pull.head_sha[:12],
                "would_carry": res.would_carry,
                "reason": res.reason,
                "old_base_ref": res.old_base_ref,
                "parent_pr": res.parent_pr,
                "from_head": res.from_head[:12] if res.from_head else None,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )


def _shadow_pr_review_attribution(
    slug: str, pull: github.PullRef, required: list[str], cutoff: str
) -> None:
    """Log whether PR-bound ``cursor[bot]`` review attribution WOULD hit (shadow only)."""
    if not _env_flag("AIGATE_PR_REVIEW_ATTRIBUTION_SHADOW", default=False):
        return
    if required != ["bugbot"]:
        return
    try:
        hit = github.bugbot_clean_review_on_head(
            slug, pull.number, pull.head_sha, cutoff
        )
        reason = "matched-clean-pr-review" if hit else "no-clean-pr-review"
    except Exception as exc:  # shadow never alters or fails the gate
        hit = False
        reason = f"error:{type(exc).__name__}"
    print(
        json.dumps(
            {
                "event": "pr-review-attribution-shadow",
                "repo": slug,
                "pr": pull.number,
                "head": pull.head_sha[:12],
                "would_attribute": hit,
                "reason": reason,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )


def _tied_to_this_pull(
    slug: str,
    pull: github.PullRef,
    required: list[str],
    signals: list[Signal],
    opened_at: str,
    decision: Decision,
) -> Decision:
    """Keep a passing AI verdict only if the review is this pull request's.

    A clean review leaves nothing on the pull request, so the only evidence is
    the check run on the commit. It counts only if it started after the base
    last changed, and only if no other pull request contains this commit.
    """
    changed = github.last_base_change(slug, pull.number)
    cutoff = changed if (changed is not None and changed > opened_at) else opened_at
    current, earlier = _split_by_opening(signals, cutoff)
    if changed is not None and changed > opened_at:
        decision = decide(required, current, earlier=earlier)
        if decision.outcome != SUCCESS:
            _shadow_retarget_carry(slug, pull, required, signals, opened_at)
            return decision
    _shadow_pr_review_attribution(slug, pull, required, cutoff)
    return _sole_pull(
        slug,
        pull,
        decision,
        run_started_at=_latest_review_started_at(required, current),
    )


def _reported_on(s: Signal) -> bool:
    """Whether a red run reviewed the code and states its final result (how
    many new findings, or none new with earlier ones still unresolved),
    rather than being cancelled or failing first."""
    # ``unposted`` is not one of these. A commit with findings that were never
    # posted cannot be greened by accepted threads, so that run must not
    # satisfy ``reviewed_since`` for an acceptance from before a retarget.
    return s.conclusion in _REPORTING and bugbot_result(s.summary).kind in (
        "found",
        "none",
    )


def _accepted_review_is_current(
    slug: str,
    pull: github.PullRef,
    required: list[str],
    signals: list[Signal],
    opened_at: str,
    decision: Decision,
    history: list[Signal] | None = None,
    reads: FindingReads | None = None,
) -> Decision:
    """Keep a green from accepted findings only if a review that reported
    findings started after the pull request's base last changed.

    Retargeting changes the change under review: findings on a small diff
    against a side branch say nothing about the diff against the new base. A
    run Bugbot cancelled after the change (it cancels on a base change) ends
    red too but reviewed nothing, so it does not count: ``history`` (every run
    on the head, with summaries) must hold a run that started strictly after
    the change and states how many findings it found.
    """
    changed = (
        reads.last_base_change(pull.number)
        if reads is not None
        else github.last_base_change(slug, pull.number)
    )
    if changed is None or changed <= opened_at:
        return decision
    current, earlier = _split_by_opening(signals, changed)
    # Strictly after the change, with a known start and a stated count: a
    # cancelled run (Bugbot cancels on a base change) reviewed nothing.
    reviewed_since = any(
        s.started_at is not None
        and s.started_at > changed
        and _reported_on(s)
        and any(is_reviewer_run(s, reviewers.REVIEWERS[key]) for key in required)
        for s in history or ()
    )
    if decide(required, current, earlier=earlier).findings_only and reviewed_since:
        return decision
    return Decision(
        outcome=FAILURE,
        title="AI review is from before the base changed",
        summary=(
            "- The review whose findings were accepted ran before this pull "
            "request's base last changed, so it reviewed a different change.\n\n"
            f"**What to do:**\n- Post `{BUGBOT_RERUN_COMMENT}` as a new top-level "
            "PR comment for a fresh review, or push a commit."
        ),
    )


def _sole_pull(
    slug: str,
    pull: github.PullRef,
    decision: Decision,
    *,
    run_started_at: str | None = None,
) -> Decision:
    """Keep ``decision`` only if no other pull request contains the head commit."""
    kwargs: dict[str, str] = {}
    if run_started_at:
        kwargs["run_started_at"] = run_started_at
    if pull.head_ref:
        kwargs["head_ref"] = pull.head_ref
    try:
        others = github.other_pulls_containing(
            slug, pull.head_sha, pull.number, **kwargs
        )
    except github.NotIndexedYetError as exc:
        return Decision(
            outcome=PENDING,
            title="Checking the AI review belongs to this pull request",
            summary=(
                f"- {exc}. GitHub indexes new commits within a few minutes.\n\n"
                f"**What to do:**\n- Nothing yet. If this persists, {_rerun()}."
            ),
            not_indexed=True,
        )
    if not others:
        return decision
    return Decision(
        outcome=FAILURE,
        title="AI review cannot be tied to this pull request",
        summary=_shared_commit_summary(
            others, github.shared_commit_reasons(slug, pull.head_sha, pull.number)
        ),
        # A human approval can still arrive while the gate waits.
        retryable=True,
    )


def _shared_commit_summary(others: list[int], reasons: dict[int, str]) -> str:
    """Why this head commit's AI review is ambiguous, per other PR, and what to do.

    The review is a check run on the commit, not on a pull request, so a
    commit another pull request has (or had) as its head may carry that pull
    request's review. A pull request stacked ON TOP of this one does not count
    (its base ends here; it never had this commit as its head).
    """
    same = [n for n in others if reasons.get(n) == github.SAME_HEAD]
    contains = [n for n in others if reasons.get(n) == github.CONTAINS]
    unknown = [n for n in others if n not in same and n not in contains]
    lines: list[str] = []
    todo: list[str] = []
    if same:
        lines.append(
            f"- {_refs(same)} {_has_have(same)} this exact commit as head. The AI "
            "review is attached to the commit, not to a pull request, so it "
            "cannot be tied to this one."
        )
        todo.append(
            f"- Push a new commit here (an empty one is enough) so the reviewer "
            f"reviews this pull request's own head (closing {_refs(same)} alone "
            "does not clear this check because commit search still lists closed "
            "pull requests)."
        )
    if contains:
        lines.append(
            f"- {_refs(contains)} also {_contain(contains)} this commit: it was "
            f"{'their' if len(contains) > 1 else 'its'} head at some point (before "
            "a later push, or a branch reused for another pull request), so the "
            "review on it may have been for that pull request."
        )
        todo.append(
            "- Push a new commit here (an empty one is enough) so the reviewer "
            "reviews this pull request's head."
        )
    if unknown:
        lines.append(
            f"- This commit is also part of {_refs(unknown)}. The AI review is "
            "attached to the commit, so it may have reviewed that pull "
            "request's change instead of this one."
        )
        todo.append(
            "- Push a new commit here so the reviewer reviews this pull request."
        )
    todo.append(
        "- Or ask someone with write access (not the author) to approve this "
        f"commit, then {_rerun()}. A pull request stacked on top of this one is "
        "not a reason for this message: nothing needs closing for a stack."
    )
    return "\n".join(lines) + "\n\n**What to do:**\n" + "\n".join(todo)


def _refs(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def _has_have(numbers: list[int]) -> str:
    return "have" if len(numbers) > 1 else "has"


def _contain(numbers: list[int]) -> str:
    return "contain" if len(numbers) > 1 else "contains"


@dataclass(frozen=True)
class Judged:
    """What ``judge_reported_findings`` decided.

    ``final``: a read failed, and ``decision`` is the verdict as it stands
    (nothing else applies to it). ``greened``: accepted findings turned a red
    review green; the caller still ties that review to this pull request
    (``_sole_pull``). ``snapshot`` holds the review threads judged.
    """

    decision: Decision
    final: bool = False
    greened: bool = False
    snapshot: dict = dataclasses.field(default_factory=dict)


def judge_reported_findings(
    slug: str,
    pull: github.PullRef,
    required: list[str],
    signals: list[Signal],
    opened_at: str,
    decision: Decision,
    reviewer_login: str,
    policy: GatePolicy | None,
    reads: FindingReads,
) -> Judged:
    """Hold ``decision`` (``decide`` on the head's runs) to the findings its
    reviewer reported on this commit, in any run: ``evaluate``'s own step,
    with the reads passed in so the approver's proof applies this one rule.

    A clean latest run does not clear findings an earlier run on the same
    commit reported, and a red one turns green only when every finding was
    accepted (``_with_accepted_findings``) by a review that is this pull
    request's (``_accepted_review_is_current``).
    """
    reported = Reported()
    history: list[Signal] = []
    snapshot: dict = {}
    # Reviewers whose findings are threads; a conclusion-only reviewer's runs
    # report nothing to judge here.
    threaded = [k for k in required if reviewers.REVIEWERS[k].has_threads]
    if (
        reviewer_login
        and threaded
        and (decision.outcome == SUCCESS or decision.findings_only)
    ):
        # GitHub lists only each check's latest run by default, so a clean
        # re-run hides the run that reported findings: read every run on the
        # commit, whenever it ran, so neither a re-run nor retargeting clears
        # them. Its summaries also say how many findings there were.
        try:
            history = reads.history(pull.head_sha)
        except github.GitHubError as exc:
            return Judged(
                _failed(f"could not read the AI review's earlier runs — {exc}"),
                final=True,
            )
        reported = _reported_findings(threaded, history)
        if reported.near_cap or (decision.outcome == SUCCESS and reported.unknown):
            decision = _history_untrusted(reported)
        elif reported.any and not decision.findings_on_head:
            decision = dataclasses.replace(decision, findings_on_head=True)
    if (
        reviewer_login
        and decision.findings_on_head
        and (decision.outcome == SUCCESS or decision.findings_only)
    ):
        was_red = decision.outcome == FAILURE
        decision = _with_accepted_findings(
            slug, pull, decision, reviewer_login, policy, reported, snapshot, reads
        )
        if was_red and decision.outcome == SUCCESS:
            # Greened by accepted findings: the review whose findings were
            # accepted must be this pull request's, by the rule a clean pass
            # meets (``_tied_to_this_pull``): started after the base last
            # changed...
            try:
                decision = _accepted_review_is_current(
                    slug, pull, required, signals, opened_at, decision, history, reads
                )
            except github.GitHubError as exc:
                return Judged(
                    _failed(
                        "could not check that the AI review is for this pull "
                        f"request — {exc}"
                    ),
                    final=True,
                )
            return Judged(
                decision, greened=decision.outcome == SUCCESS, snapshot=snapshot
            )
    return Judged(decision, snapshot=snapshot)


class _Unread:
    """Marker for "``evaluate`` reads the config itself" (``None`` means absent)."""


UNREAD = _Unread()


def evaluate(
    slug: str,
    pull: github.PullRef,
    reviewer_login: str,
    *,
    human_fallback: bool = True,
    gate_text: str | _Unread | None = UNREAD,
    signals: list[Signal] | None = None,
) -> Decision:
    """Decide the gate for ``pull``: the one verdict every mode reports.

    ``human_fallback`` lets a qualifying human approval stand in for a non-clean
    AI review. A consumer that must act on a clean AI review only can turn it
    off.

    ``gate_text`` is ``.github/ai-gate.yml`` as already read from the BASE
    branch (``None`` if absent), for a caller that needs the same file for its
    own checks and should not read it twice. Left unset, it is read here.
    ``signals`` are the head's check runs as already read by such a caller
    (the approver's proof step); left unset, they are read here. Either way
    the same rule decides.

    Configuration and GitHub read failures become a FAILURE decision instead of
    raising, so the enforcing caller always posts a red check. A bare exit
    would leave any earlier green check on this head SHA in place.
    """
    # A malformed or unreadable config fails closed.
    try:
        if isinstance(gate_text, _Unread):
            gate_text = github.read_config_text(slug, pull.base_ref, GATE_CONFIG_PATH)
        required, policy = load_gate_config(gate_text, slug)
    except (ConfigError, PolicyError) as exc:
        return _failed(
            f"configuration error — {exc}",
            f"Fix `{GATE_CONFIG_PATH}` on `{pull.base_ref}` in its own pull request "
            f"(the gate reads it from the base branch, so fixing it here does "
            f"nothing), then {_rerun('re-run this gate')}.",
        )
    except github.GitHubError as exc:
        return _failed(f"could not read the gate configuration — {exc}")

    try:
        if signals is None:
            signals = github.review_signals(slug, pull.head_sha)
        opened_at = _opened_at(slug, pull)
    except github.GitHubError as exc:
        return _failed(f"could not read the AI review — {exc}")
    if any(is_no_review(s) for s in signals):
        # A caller's runs (or GitHub's latest-only listing) show a cancelled
        # run, which is no review: decide on every run instead, so the review
        # before it is the one that counts (``decide`` skips cancelled runs).
        try:
            signals = github.signals_for(slug, pull.head_sha, all_runs=True)
        except github.GitHubError as exc:
            return _failed(f"could not read the AI review's earlier runs — {exc}")
    _report_unknown_wordings(slug, pull.number, signals)
    current, earlier = _split_by_opening(signals, opened_at)
    # Bugbot skipped this head (a rebase or a merge of the base left the pull
    # request's change as it reviewed it): its clean review of the earlier
    # head stands in for it (aigate.carry).
    carried = _carry(slug, pull, required, current, opened_at)
    if carried is not None:
        signals = [*signals, carried.signal]
        current = [*current, carried.signal]
    decision = decide(required, current, earlier=earlier)
    if carried is None and decision.outcome == PENDING and carry.skipped_only(current):
        # Shadow: measure when a post-retarget skip would carry via
        # diff-invariant patch equivalence across a parent merge.
        _shadow_retarget_carry(slug, pull, required, signals, opened_at)
    carried_note = ""
    if carried is not None:
        carried_note = (
            f"Bugbot skipped this commit as unchanged since its clean review "
            f"of {carried.from_head[:12]}, which it carries."
        )
        if carried.over_base_push:
            carried_note += (
                " The base was force-pushed since that review; the pull "
                "request's diff is still the one reviewed, patch for patch."
            )
    # Findings are review threads, and only a reviewer that posts threads has
    # them. When every required reviewer is conclusion-only, no thread is a
    # finding: its verdict is its check, cleared by a re-review or a human.
    if reviewers.thread_reviewer_login(required) is None:
        reviewer_login = ""
    if decision.outcome == SUCCESS:
        # Only a passing review needs proving to be this pull request's, which
        # keeps the extra lookups (one of them a rate-limited search) rare.
        try:
            decision = _tied_to_this_pull(
                slug, pull, required, signals, opened_at, decision
            )
        except github.GitHubRefusalError as exc:
            # A retry returns the same answer. Fall through so a qualifying
            # approval of this head can still stand in, as it does for any
            # other red verdict. A failed read stays transient below.
            _log_shared_commit_refusal(slug, pull, exc)
            decision = _shared_head_undecided(exc)
        except github.GitHubError as exc:
            return _failed(
                f"could not check that the AI review is for this pull request — {exc}"
            )
    if carried_note and decision.outcome == SUCCESS:
        # After ``_tied_to_this_pull``, which decides again (and words the
        # verdict afresh) when the base changed since the pull request opened.
        decision = dataclasses.replace(
            decision, summary=f"{decision.summary}\n\n{carried_note}"
        )
    judged = judge_reported_findings(
        slug,
        pull,
        required,
        signals,
        opened_at,
        decision,
        reviewer_login,
        policy,
        _gh_finding_reads(slug, pull.number),
    )
    decision = judged.decision
    if judged.final:
        return decision
    if judged.greened:
        # ... and no other pull request containing the commit (the search
        # ``_sole_pull`` reads is the gate's own, not part of ``reads``).
        try:
            decision = _sole_pull(slug, pull, decision)
        except github.GitHubRefusalError as exc:
            _log_shared_commit_refusal(slug, pull, exc)
            decision = _shared_head_undecided(exc)
        except github.GitHubError as exc:
            return _failed(
                f"could not check that the AI review is for this pull request — {exc}"
            )
    # The review threads the findings were judged on, for the policy to judge
    # the same snapshot.
    snapshot = judged.snapshot
    if human_fallback and decision.outcome == FAILURE:
        decision = _with_open_findings(slug, pull, decision, reviewer_login)
    if human_fallback and decision.outcome != SUCCESS:
        decision = _with_human_fallback(slug, pull, decision)

    # Under a policy a clean AI review is necessary but not sufficient: finding
    # dispositions and required sign-offs decide the rest. Errors fail closed.
    if policy is not None and decision.outcome == SUCCESS:
        before_policy = decision
        try:
            decision = _enforce(
                slug,
                pull,
                policy,
                reviewer_login,
                snapshot.get("threads"),
                override_open_findings=before_policy.via_human_fallback,
            )
        except github.GitHubRefusalError as exc:
            # A re-run hits the same refusal, and the generic human fallback
            # must not override the policy's named reviewers.
            return _failed(
                f"the escalation policy cannot be judged automatically — {exc}",
                "No approval or re-run clears this on its own. When the message "
                "names a team, the approver token cannot see it. Ask a repository "
                "administrator to review the pull request and the repository's "
                "escalation policy.",
                rerun_helps=False,
            )
        except github.GitHubError as exc:
            return _failed(f"could not evaluate the escalation policy — {exc}")
        # The policy decision knows nothing about the human fallback and its
        # title says "AI review passed". Restore the fallback's title, flag and
        # explanation so the result does not claim a clean AI review.
        if before_policy.via_human_fallback and decision.outcome == SUCCESS:
            decision = dataclasses.replace(
                decision,
                title="Human approval in place of AI review (escalation policy also satisfied)",
                summary=f"{before_policy.summary}\n\n{decision.summary}",
                via_human_fallback=True,
                findings_outstanding=before_policy.findings_outstanding,
            )
        elif before_policy.accepted_by and decision.outcome == SUCCESS:
            # The policy accepted the findings the green stood on: keep who
            # resolved them, so the green does not read as a clean review.
            decision = dataclasses.replace(
                decision, accepted_by=before_policy.accepted_by
            )
    # Opt-in: a CODEOWNERS-covered change is not green on the AI review alone.
    # The gate (``human_fallback``) goes green when a qualifying person already
    # approved this head, including a non-clean review turned green above
    # (``via_human_fallback``). The approver calls with ``human_fallback``
    # false and must not turn that one approval into its own APPROVE, so a
    # covered path stays withheld. Policy failures stay failures.
    if decision.outcome == SUCCESS and not decision.via_human_fallback:
        held = _with_codeowners(
            slug, pull, gate_text, decision, human_fallback=human_fallback
        )
        if held is not None:
            decision = held
    return decision


# How many covered paths the withhold names. The rest are counted.
_COVERED_SHOWN = 20


def _with_codeowners(
    slug: str,
    pull: github.PullRef,
    gate_text: str | _Unread | None,
    decision: Decision,
    *,
    human_fallback: bool,
) -> Decision | None:
    """The codeowners withhold, or ``None`` when ``decision`` stands.

    ``codeowners.mode: require_human`` keeps a green verdict red when a changed
    path has a CODEOWNERS owner. Team membership is not resolved: the token
    often cannot read organisation members (GitHub answers 404), and failing
    closed on that would leave a team-owned path red after a person had
    approved it. Coverage is the CODEOWNERS text.

    With ``human_fallback`` (the gate), a qualifying approval is enough on its
    own, so CODEOWNERS is not read once one is on the head — an unreadable
    file cannot turn that approval red. Without it (the approver), a covered
    path is always withheld: the approver must not submit its own APPROVE on
    top of the person's.

    ``None`` means the caller keeps ``decision`` (mode off, nothing covered, or,
    for the gate, a person already approved). A returned decision replaces it.
    """
    if isinstance(gate_text, _Unread):
        # evaluate() has already resolved the file; this is a guard.
        return _failed("could not read the gate configuration — it was not loaded")
    try:
        mode = codeowners_mode(gate_text)
    except ConfigError as exc:
        return _failed(f"configuration error — {exc}")
    if mode != CODEOWNERS_REQUIRE_HUMAN:
        return None
    approvers: list[str] | None = None
    approval_error: github.GitHubError | None = None
    if human_fallback:
        try:
            approvers = _human_fallback_approvers(slug, pull)
        except github.GitHubError as exc:
            approval_error = exc
        else:
            if approvers:
                return None
    try:
        paths = github.changed_paths(slug, pull.number)
    except github.GitHubRefusalError as exc:
        # The 3000-file cap does not shrink on a retry, and the approver would
        # otherwise treat this as a failed read (retry, then the dead-letter
        # queue) and tell the author to re-run. A person approving is what
        # changes the verdict.
        return _failed(
            f"could not read the changed files — {exc}",
            "GitHub will not return the full file list, so this check cannot "
            "see every covered path, and a re-run reads the same list. Ask "
            "someone with write access who is not the author to approve this "
            "commit.",
            rerun_helps=False,
        )
    except github.GitHubError as exc:
        return _failed(f"could not read the changed files — {exc}")
    try:
        text = github.read_codeowners(slug, pull.base_ref)
    except github.GitHubError as exc:
        return _failed(f"could not read CODEOWNERS — {exc}")
    rules = codeowners.parse(text or "")
    covered = codeowners.covered_paths(rules, paths)
    if not covered:
        return None
    if approval_error is not None:
        return _failed(f"could not read approving reviews — {approval_error}")
    return _codeowners_hold(decision, rules, covered)


def _codeowners_hold(
    decision: Decision, rules: list[codeowners.Rule], covered: tuple[str, ...]
) -> Decision:
    """A red verdict the run does not poll for.

    Waiting here would re-evaluate every covered pull request until the
    workflow's timeout. A same-repository approval is picked up when the
    approver App re-runs the job; a fork needs a manual re-run. The gate
    check itself goes green on that later run, because a qualifying approval
    clears the withhold.
    """
    lines = [
        "The AI review gate would be green. This pull request changes files "
        "CODEOWNERS assigns an owner, so this check stays red until a person "
        "approves this commit. This run does not wait for that approval.",
        "",
        "Covered files:",
    ]
    for path in covered[:_COVERED_SHOWN]:
        owners = ", ".join(codeowners.owners_for_path(rules, path))
        lines.append(f"- {safe_inline(path)} — {safe_inline(owners)}")
    rest = len(covered) - min(len(covered), _COVERED_SHOWN)
    if rest:
        lines.append(f"- and {rest} more")
    lines += [
        "",
        "Team owners are not looked up. The gate's token often cannot read "
        "organisation members, so an unreadable team does not fail this check "
        "and a person does not have to be proved a member of it. An approval "
        "of this commit from someone with write access who is not the author "
        "turns the gate green. GitHub's own code owner review is unchanged.",
        "",
        decision.summary,
        "",
        "**What to do:**",
        "- Ask a code owner, or anyone else with write access who is not the "
        "author, to approve this commit. A new push needs a new approval.",
        "- On a pull request from this repository, the approver App re-runs "
        "the job after that approval, where it has Actions: write. A pull "
        "request from a fork needs someone to re-run the job.",
    ]
    return Decision(
        outcome=FAILURE,
        title="Code owner review required",
        summary="\n".join(lines),
        retryable=False,
        codeowners_hold=True,
        findings_on_head=decision.findings_on_head,
        accepted_by=decision.accepted_by,
        findings_outstanding=decision.findings_outstanding,
    )


# Result lines already reported by this process (one gate run reads a commit
# more than once).
_REPORTED_WORDINGS: set[tuple[str, int, str]] = set()


def _report_unknown_wordings(slug: str, number: int, signals: list[Signal]) -> None:
    """One stderr line per Bugbot result line the gate does not know: the
    approver's alarm quotes it (``UNKNOWN_WORDING_EVENT``). The text is Bugbot's
    own summary line, already on the pull request."""
    for line in unknown_result_lines(signals):
        key = (slug, number, line)
        if key in _REPORTED_WORDINGS:
            continue
        _REPORTED_WORDINGS.add(key)
        record = {
            "event": UNKNOWN_WORDING_EVENT,
            "repo": slug,
            "pr": number,
            "line": line[:300],
        }
        print(json.dumps(record), file=sys.stderr)


def _carry(
    slug: str,
    pull: github.PullRef,
    required: list[str],
    current: list[Signal],
    opened_at: str,
) -> carry.Carried | None:
    """``carry.carried_review`` with the gate's own reads, then
    ``carry.base_push_carried_review`` for a base force-pushed since the
    review; None on a failed read (the gate then waits for a review, as it
    would without a carry)."""
    if not carry.skipped_only(current):
        return None
    try:
        reads = carry.remembered(github.carry_reads(slug))
    except github.GitHubError:
        return None
    try:
        carried = carry.carried_review(
            reads,
            number=pull.number,
            head=pull.head_sha,
            opened_at=opened_at,
            required=required,
            signals=current,
        )
    except github.GitHubError:
        carried = None
    if carried is not None:
        return carried
    try:
        return carry.base_push_carried_review(
            github.base_push_reads(slug, reads),
            number=pull.number,
            head=pull.head_sha,
            opened_at=opened_at,
            required=required,
            signals=current,
            base_ref=pull.diff_base_ref,
            head_ref=pull.head_ref,
        )
    except Exception as exc:
        # Not only a failed read: a bug in this newer carry must cost a carry,
        # never the gate run. It is logged so it does not pass unseen.
        print(
            json.dumps(
                {
                    "event": "base-push-carry-error",
                    "repo": slug,
                    "pr": pull.number,
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return None


# Fold order for same-head pull requests: a red beats a pending beats a green.
_STRICTNESS = {FAILURE: 2, PENDING: 1, SUCCESS: 0}


def _evaluate_head(slug: str, pull: github.PullRef, reviewer_login: str) -> Decision:
    """Decide the verdict for a head SHA across every open pull request on it.

    The check is posted on the commit, and GitHub shows it on every pull request
    with that head. Taking the strictest verdict stops a second pull request
    into a base with a weaker config from greening the real one. Each pull
    request is judged against its own base config. Listing failures fail closed.
    """
    try:
        refs = github.open_pull_refs_for_sha(slug, pull.head_sha)
    except github.GitHubError as exc:
        return _failed(f"could not list pull requests for {pull.head_sha} — {exc}")

    # Always include the triggering pull request, even if the listing lagged.
    by_number = {p.number: p for p in refs}
    by_number[pull.number] = pull

    decisions = [evaluate(slug, p, reviewer_login) for p in by_number.values()]
    worst = max(decisions, key=lambda d: _STRICTNESS[d.outcome])
    if len(decisions) > 1:
        note = (
            f"Judged across {len(decisions)} open pull requests that share this "
            f"commit as their head; showing the strictest. A green here requires "
            f"every one of them to pass, so a second pull request from this commit "
            f"into a weaker base cannot green the others."
        )
        worst = dataclasses.replace(worst, summary=f"{note}\n\n{worst.summary}")
    return worst


def _env_int(name: str, default: int) -> int:
    """Read a non-negative integer from the environment, or ``default``.

    A missing, blank or unparseable value yields the default rather than
    crashing the gate.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _wait_for_terminal(
    slug: str,
    pull: github.PullRef,
    reviewer_login: str,
    initial: Decision,
    wait_seconds: int,
) -> Decision:
    """Re-evaluate in-run until the verdict is final or ``wait_seconds`` elapse.

    A ruleset-required workflow runs only on ``pull_request`` events; GitHub
    ignores ``check_run`` and ``pull_request_review`` for it. So the gate cannot
    be re-triggered when the reviewer finishes and must wait within this run,
    polling every ``AIGATE_POLL_SECONDS``. On timeout the last decision stands
    and the job fails closed.
    """
    poll = max(1, _env_int("AIGATE_POLL_SECONDS", 20))
    decision = initial
    elapsed = 0
    # Poll while the verdict is retryable, not just PENDING, so a late required
    # approval can also turn the gate green.
    while decision.retryable and elapsed < wait_seconds:
        nap = min(poll, wait_seconds - elapsed)
        time.sleep(nap)
        elapsed += nap
        if _pushed_past(slug, pull):
            # A newer push has its own run queued behind this one; stop waiting.
            break
        decision = _evaluate_head(slug, pull, reviewer_login)
    return decision


def _live_pull(slug: str, number: int) -> dict:
    """Return the pull request's current state, or ``{}`` if unreadable.

    A re-run replays the original event payload, so its ``draft`` flag and head
    can be stale.
    """
    try:
        return github.pull_detail(slug, number) or {}
    except github.GitHubError:
        return {}


def _pull_identity(slug: str, pull: github.PullRef) -> dict | None:
    """What the verdict is for: state, base, last retarget, head, default branch.

    ``None`` when it cannot be read (then nothing is posted).
    """
    try:
        live = github.pull_detail(slug, pull.number)
        retargeted = github.last_base_change(slug, pull.number)
    except github.GitHubError:
        return None
    if not isinstance(live, dict):
        return None
    base = live.get("base") or {}
    head_sha = (live.get("head") or {}).get("sha")
    diff_base_ref = base.get("ref") or None
    merge_base = None
    if diff_base_ref and isinstance(head_sha, str) and head_sha:
        try:
            merge_base = github.merge_base_sha(slug, diff_base_ref, head_sha)
        except github.GitHubError:
            merge_base = None
    return {
        "state": live.get("state"),
        "base": github.landing_branch(live),
        # Keep merge-base SHA separate from pull.base.sha so a compare failure
        # never mixes the two and triggers false base_sha drift.
        "merge_base_sha": merge_base,
        "diff_base_sha": base.get("sha") or None,
        "retargeted_at": retargeted,
        "head": head_sha,
        "default_branch": (base.get("repo") or {}).get("default_branch"),
    }


def _still_the_same(slug: str, pull: github.PullRef, before: dict | None) -> str | None:
    """``None`` when the pull request is still the one the verdict was reached for.

    Otherwise what changed. Compared right before posting: open, the same
    base as the event and as at the start, the same base commit SHA (catches a
    parent-branch force-push on a native stack), no retarget in between (the
    timeline's last base change, so away-and-back counts), the same head,
    and with ``AIGATE_DEFAULT_BRANCH_ONLY`` a base that is the default branch.
    Unreadable now or at the start: changed.
    """
    now = _pull_identity(slug, pull)
    if before is None or now is None:
        return "unreadable"
    if now["state"] != "open":
        return f"state {now['state']}"
    if now["base"] != pull.base_ref or now["base"] != before["base"]:
        return f"base {before['base']} -> {now['base']}"
    if (
        before.get("merge_base_sha") is not None
        or now.get("merge_base_sha") is not None
    ):
        if now.get("merge_base_sha") is None or before.get("merge_base_sha") is None:
            return "unreadable"
        if now["merge_base_sha"] != before["merge_base_sha"]:
            return "base_sha moved"
    else:
        if before.get("diff_base_sha") and now.get("diff_base_sha") != before.get(
            "diff_base_sha"
        ):
            return "base_sha moved"
        if pull.diff_base_sha and now.get("diff_base_sha") != pull.diff_base_sha:
            return "base_sha moved"
    if now["retargeted_at"] != before["retargeted_at"]:
        return "retargeted"
    if now["head"] != pull.head_sha or now["head"] != before["head"]:
        return "head moved"
    if _env_flag("AIGATE_DEFAULT_BRANCH_ONLY", default=False) and (
        not now["default_branch"] or now["base"] != now["default_branch"]
    ):
        return f"base {now['base']} is not the default branch"
    return None


def _pushed_past(slug: str, pull: github.PullRef) -> bool:
    """Return True only when the live head is readable and is not ours."""
    live = (_live_pull(slug, pull.number).get("head") or {}).get("sha")
    return bool(live) and live != pull.head_sha


def cmd_gate(args: argparse.Namespace) -> int:
    slug = github.repo_slug()
    event = github.read_event()
    if args.shadow:
        return _gate_shadow(slug, event, args.reviewer_login)

    pull = github.resolve_pull(event, slug)
    # With AIGATE_RECHECK_BEFORE_POST the pull request's identity is taken now
    # and must still hold right before the verdict is posted (``_still_the_same``).
    recheck = _env_flag("AIGATE_RECHECK_BEFORE_POST", default=False)
    before = _pull_identity(slug, pull) if recheck else None
    decision = _evaluate_head(slug, pull, args.reviewer_login)

    # A ruleset-required workflow is not re-triggered when the reviewer finishes,
    # so optionally wait for it here.
    wait_seconds = _env_int("AIGATE_WAIT_SECONDS", 0)
    live = _live_pull(slug, pull.number) if decision.outcome == PENDING else {}
    # The approver re-runs only a same-repository pull request's gate run (a
    # fork's never: rule (d)); unknown counts as a fork, so no text promises
    # a re-run that will not come. Read only when the text needs it.
    known: list[bool] = []

    def fork() -> bool:
        if not known:
            known.append(
                _from_fork(slug, _with_head_repo(slug, pull.number, live, event))
            )
        return known[0]

    drafted = False
    if (
        decision.outcome == PENDING
        and live.get("draft")
        and not _reviewer_has_posted(slug, pull)
    ):
        # Bugbot does not review drafts, so do not wait for a review that is not
        # coming. Still fail closed rather than skip: a skipped required workflow
        # counts as success. A review already running on a draft is waited for.
        decision = _draft_decision(fork=fork())
        wait_seconds = 0
        drafted = True
    elif wait_seconds > 0 and decision.retryable:
        decision = _wait_for_terminal(
            slug, pull, args.reviewer_login, decision, wait_seconds
        )

    if _pushed_past(slug, pull):
        # This commit is no longer the head; its verdict must not overwrite the
        # current head's check or comment.
        print(
            f"ai-gate: {pull.head_sha[:8]} is no longer the head of #{pull.number}; "
            f"the newer push has its own gate run. Nothing posted.",
            file=sys.stderr,
        )
        _result_line(pull, decision, check_run_id=None, pushed_past=True)
        return 1

    if not decision.ok and decision.rerun_helps:
        decision = _with_rerun_hint(decision, wait_seconds, fork=fork())
    note = os.environ.get("AIGATE_SUMMARY_NOTE", "").strip()
    if note:
        # A caller's one line about how this verdict was reached (for example
        # where its configuration came from), at the end of the summary.
        decision = dataclasses.replace(
            decision, summary=f"{decision.summary}\n\n{note}"
        )

    stream = sys.stdout if decision.ok else sys.stderr
    print(f"ai-gate: {decision.title}", file=stream)
    print(decision.summary, file=stream)
    _step_summary(f"### AI review gate — {decision.title}\n\n{decision.summary}")
    if recheck:
        changed = _still_the_same(slug, pull, before)
        if changed is not None:
            # The verdict was reached for a pull request that is not this one
            # any more (retargeted, closed, a new base): never posted.
            print(
                f"ai-gate: #{pull.number} changed during the evaluation ({changed}); "
                f"nothing posted.",
                file=sys.stderr,
            )
            _result_line(
                pull, decision, check_run_id=None, pushed_past=False, stale=changed
            )
            return 1
    if drafted and os.environ.get("GITHUB_ACTIONS") == "true":
        # A notice, not an error, in the run's log: red by design.
        print(f"::notice title={CHECK_RUN_NAME}::{DRAFT_TITLE}")
    elif not decision.ok and os.environ.get("GITHUB_ACTIONS") == "true":
        # Shown at the top of the job page, where clicking the red check
        # lands: the reason and the first thing to do, not buried in the log.
        print(_error_annotation(decision))
    diff_base_sha = (
        (before.get("merge_base_sha") or before.get("diff_base_sha"))
        if isinstance(before, dict)
        else None
    ) or pull.diff_base_sha
    external_id = github.gate_external_id(pull.number, diff_base_sha, pull.head_sha)
    check_run_id, reused = _publish_gate_check(
        slug,
        pull.head_sha,
        decision.outcome,
        decision.title,
        decision.summary,
        external_id=external_id,
    )
    if _env_flag("AIGATE_POST_COMMENT", default=True):
        _post_gate_comment(
            slug,
            pull.number,
            pull.head_sha,
            decision.outcome,
            decision.title,
            decision.summary,
            decision.via_human_fallback,
        )
    _result_line(
        pull,
        decision,
        check_run_id=check_run_id,
        pushed_past=False,
        reused=reused,
        external_id=external_id,
    )
    return 0 if decision.ok else 1


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("false", "0", "no")


# The one machine-readable line ``gate`` prints when ``AIGATE_RESULT_JSON`` is
# true, for a caller that runs the gate as a program rather than reading the
# job status: what it decided, and whether and as which check run it published
# that. The human-readable output is unchanged either way.
RESULT_EVENT = "ai-gate-result"
# The line printed with it: what the run's GitHub calls cost in time.
CALL_TIMING_EVENT = "call-timing"


def _result_line(
    pull: github.PullRef,
    decision: Decision,
    *,
    check_run_id: int | None,
    pushed_past: bool,
    reused: bool = False,
    stale: str | None = None,
    external_id: str | None = None,
) -> None:
    if not _env_flag("AIGATE_RESULT_JSON", default=False):
        return
    record: dict[str, object] = {
        "event": RESULT_EVENT,
        "pr": pull.number,
        "head_sha": pull.head_sha,
        "outcome": decision.outcome,
        "posted": check_run_id is not None,
        "check_run_id": check_run_id,
        "reused": reused,
        "stale": stale,
        "pushed_past": pushed_past,
        "transient": decision.transient,
        "not_indexed": decision.not_indexed,
        "title": decision.title,
        "summary": decision.summary,
    }
    if external_id is not None:
        record["external_id"] = external_id
    print(json.dumps(record, sort_keys=True))
    print(
        json.dumps(
            {"event": CALL_TIMING_EVENT, "pr": pull.number, **github.call_timing()},
            sort_keys=True,
        )
    )


def _reviewer_has_posted(slug: str, pull: github.PullRef) -> bool:
    """Return True if a known AI reviewer has reviewed (any state) this pull request.

    A read failure returns True, so the gate waits as usual rather than abort a
    review that may be running.
    """
    try:
        current, _ = _split_by_opening(
            github.signals_for(slug, pull.head_sha), _opened_at(slug, pull)
        )
    except github.GitHubError:
        return True
    return any(
        is_reviewer_run(s, r) for s in current for r in reviewers.REVIEWERS.values()
    )


# How a stopped gate run gets another go without a push: the approver
# re-runs it once the review lands (ai-gate-approver, gate_rerun.py), and the
# bot command asks it to look now.
AUTO_RERUN_NOTE = (
    "This re-runs automatically when the pull request is marked ready, the "
    "review lands, a person approves or a finding is resolved. You don't need "
    "to re-run it."
)
# The approver never re-runs a fork's gate run: a maintainer does.
FORK_RERUN_NOTE = (
    "This pull request is from a fork, so the bot does not re-run its gate: "
    "once the review is in, a maintainer re-runs it with “Re-run jobs”, or a "
    "push re-runs it."
)


def _event_pull(event: object) -> dict:
    pull = event.get("pull_request") if isinstance(event, dict) else None
    return pull if isinstance(pull, dict) else {}


def _head_repo(pull: dict) -> object:
    return ((pull.get("head") or {}).get("repo") or {}).get("full_name")


def _with_head_repo(slug: str, number: int, live: dict, event: object) -> dict:
    """The pull request as far as its head repository is known: the live one
    already read, else the event's, else read live now (an event that names
    no pull request: a check run, a re-run)."""
    for pull in (live, _event_pull(event)):
        if _head_repo(pull):
            return pull
    return _live_pull(slug, number)


def _from_fork(slug: str, pull: dict) -> bool:
    """Whether the pull request's head is in another repository (or unknown)."""
    repo = _head_repo(pull)
    return not isinstance(repo, str) or repo.lower() != slug.lower()


DRAFT_TITLE = "Draft pull request — nothing to fix yet"


def _draft_decision(*, fork: bool = False) -> Decision:
    # Still a failing verdict: a required job that is skipped or green on a
    # draft would count as a pass once the draft is marked ready. Only the
    # words say it is expected. A same-repository draft needs no re-run by
    # hand (no button offered); a fork's keeps it, for its maintainer.
    then = (
        "it, and this gate re-runs on its own. You don't need to re-run it."
        if not fork
        else f"it. {FORK_RERUN_NOTE}"
    )
    return Decision(
        outcome=PENDING,
        title=DRAFT_TITLE,
        summary=(
            "- This pull request is a draft. Cursor Bugbot does not review "
            "drafts, so the gate cannot pass yet. Nothing is wrong with the "
            "change.\n\n**What to do:**\n"
            f"- Mark the pull request **Ready for review**. Bugbot then reviews {then}"
        ),
        rerun_helps=fork,
    )


def _with_rerun_hint(
    decision: Decision, wait_seconds: int, *, fork: bool = True
) -> Decision:
    """Say the run has stopped, and link the button that re-runs it.

    A ruleset-required gate re-runs only on a push, not on an approval or a late
    review, so the re-run should be one click away. A caller that replaced the
    re-run instruction (``AIGATE_RERUN_INSTRUCTION``) is not a workflow run, so
    nothing here applies to it, whatever the environment says.
    """
    if os.environ.get("AIGATE_RERUN_INSTRUCTION", "").strip():
        return decision
    notes = []
    if decision.outcome == PENDING and wait_seconds > 0:
        notes.append(
            f"The gate stopped waiting after {wait_seconds // 60} minutes. "
            f"{FORK_RERUN_NOTE if fork else AUTO_RERUN_NOTE}"
        )
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo, run = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
    if repo and run:
        link = f"[Re-run the gate]({server}/{repo}/actions/runs/{run})"
        notes.append(
            f"{link} with “Re-run jobs” once the review is in. A push re-runs "
            f"it too."
            if fork
            else f"{link} with “Re-run jobs”, or comment `/ai-gate check`, "
            f"only if it has not re-run itself a few minutes after the review "
            f"landed or a person approved. A push re-runs it too."
        )
    if not notes:
        return decision
    return dataclasses.replace(
        decision, summary=decision.summary + "\n\n" + "\n".join(notes)
    )


def _gate_shadow(slug: str, event: dict, reviewer_login: str) -> int:
    """Evaluate as enforcing would, report the verdict, and never block.

    The verdict goes to the job log, the step summary and a neutral shadow
    check on the head commit. Always returns 0.
    """
    try:
        pull = github.resolve_pull(event, slug)
    except github.GitHubError as exc:
        print(f"ai-gate SHADOW: could not resolve the pull request — {exc}")
        return 0

    decision = evaluate(slug, pull, reviewer_login)
    verdict = decision.outcome.upper()
    title = f"Shadow — would be {verdict}: {decision.title}"
    summary = (
        "**Shadow mode: this check enforces nothing.** It reports what the "
        f"enforcing `{CHECK_RUN_NAME}` check would decide for this commit.\n\n"
        f"{decision.summary}"
    )
    print(
        f"ai-gate SHADOW — {slug}#{pull.number} would be {verdict} (enforces nothing)"
    )
    print(decision.summary)
    _step_summary(f"### AI review gate (shadow) — would be {verdict}\n\n{summary}")
    try:
        github.post_check_run(
            slug,
            pull.head_sha,
            SHADOW_CHECK_RUN_NAME,
            "completed",
            "neutral",
            title,
            summary,
        )
    except github.GitHubError as exc:
        print(f"ai-gate: could not post the {SHADOW_CHECK_RUN_NAME} check-run — {exc}")
    return 0


def _enforce(
    slug: str,
    pull: github.PullRef,
    policy: GatePolicy,
    reviewer_login: str,
    raw: dict | None = None,
    *,
    override_open_findings: bool = False,
) -> Decision:
    """Gather the facts for the escalation policy and evaluate it.

    Policy, CODEOWNERS and configuration come from the base branch. Missing or
    ambiguous data raises ``GitHubError`` so the caller fails closed. ``raw``
    is the review-thread payload already judged for reported findings
    (``_with_accepted_findings``): the policy judges that same snapshot, so a
    thread deleted in between cannot pass one check and miss the other.
    """
    paths = github.changed_paths(slug, pull.number)
    tier_result = classify(paths)

    if reviewer_login:
        if raw is None:
            raw = github.review_threads(slug, pull.number)
        if threads.has_more_threads(raw):
            raise github.GitHubRefusalError(
                f"pull request #{pull.number} has more than "
                f"{github.MAX_REVIEW_THREADS} review threads; "
                f"refusing to judge a truncated list."
            )
        pr_author, findings = threads.parse_review_threads(raw, reviewer_login)
    else:
        # Every required reviewer is conclusion-only: no thread is a finding,
        # so the threads are not read (nor CODEOWNERS for dismissals below).
        pr_author, findings = github.pull_author(slug, pull.number), []
    if pr_author is None:
        raise github.GitHubRefusalError(
            f"could not determine the author of {slug}#{pull.number}; "
            f"non-author checks are impossible without it."
        )

    memberships = github.TeamMemberships()

    # CODEOWNERS decides who may dismiss a finding only when no
    # security_dismissal_reviewers is configured.
    rules: list[codeowners.Rule] = []
    if findings and policy.security_dismissal_reviewers is None:
        rules = codeowners.parse(github.read_codeowners(slug, pull.base_ref) or "")

    verdicts = []
    roles: dict[str, str | None] = {}
    for finding in findings:
        eligible = False
        if (
            rules
            and finding.is_resolved
            # An outdated thread's code has moved since it was resolved, so the
            # owner accepted an earlier state. Such a resolution needs sign-off,
            # just as approvals are bound to the head commit.
            and not finding.is_outdated
            and finding.resolved_by_login
            and finding.resolved_by_login != pr_author
            # Like a maintainer: a bare resolve says nothing about why.
            and finding.replied_by(finding.resolved_by_login)
            and finding.path
        ):
            owners = codeowners.owners_for_path(rules, finding.path)
            owner_teams = frozenset(o.lstrip("@") for o in owners if "/" in o)
            eligible = codeowners.is_eligible_resolver(
                owners,
                finding.resolved_by_login,
                memberships.teams_of(finding.resolved_by_login, owner_teams),
            )
        facts = threads.to_facts(
            finding,
            pr_author_login=pr_author,
            # No machine-evidence source exists yet. Do not use
            # ``finding.is_outdated`` here: any edit near the anchored code
            # marks a thread outdated, which the author controls and which does
            # not show the problem was fixed.
            has_machine_evidence=False,
            resolver_is_eligible_owner=eligible,
            resolver_is_maintainer_with_reply=_maintainer_accepted(
                slug, finding, roles, pull.head_sha
            ),
        )
        verdicts.append(dispose(facts))

    reviews = github.pull_reviews(slug, pull.number)
    logins = escalation.approving_logins(
        reviews, head_sha=pull.head_sha, pr_author=pr_author
    )
    if logins:
        changed = github.last_base_change(slug, pull.number)
        if changed is not None:
            logins = escalation.approving_logins(
                reviews,
                head_sha=pull.head_sha,
                pr_author=pr_author,
                not_before=changed,
            )
    approvals = [
        escalation.Approval(
            login,
            memberships.teams_of(login, policy.team_handles()),
            can_write=_can_write(slug, login),
        )
        for login in logins
    ]

    return escalation.evaluate(
        policy=policy,
        tier_result=tier_result,
        findings=findings,
        verdicts=verdicts,
        approvals=approvals,
        changed_paths=paths,
        override_open_findings=(
            override_open_findings or any(a.can_write for a in approvals)
        ),
    )


def _unchanged_run(
    head_sha: str,
    outcome: Outcome,
    title: str,
    summary: str,
    *,
    external_id: str | None = None,
) -> int | None:
    """The id of a check run that already shows exactly this verdict, if any.

    ``AIGATE_UNCHANGED_CHECK_RUN`` is a JSON object a caller may pass: the
    newest ``ai-review-gate`` run it knows of on this head, as ``id``,
    ``head_sha``, ``status``, ``conclusion``, ``title``, ``summary`` and
    (optionally) ``external_id``. When this evaluation would post the same
    verdict (same head, state, title, summary and ``external_id`` when set),
    posting again only adds a run, and a head keeps a bounded number of them;
    that run is reported instead. Anything malformed means "post".
    """
    raw = os.environ.get("AIGATE_UNCHANGED_CHECK_RUN", "").strip()
    if not raw:
        return None
    try:
        known = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(known, dict):
        return None
    run_id = known.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        return None
    status, conclusion = _CHECK_STATE[outcome]
    same = (
        known.get("head_sha") == head_sha
        and known.get("status") == status
        and known.get("conclusion") == conclusion
        and known.get("title") == title
        and known.get("summary") == summary[:60000]
        and (external_id is None or known.get("external_id") == external_id)
    )
    return run_id if same else None


def _publish_gate_check(
    slug: str,
    head_sha: str,
    outcome: Outcome,
    title: str,
    summary: str,
    *,
    external_id: str | None = None,
) -> tuple[int | None, bool]:
    """Post the verdict, or reuse an identical run; ``(run id, reused)``."""
    if os.environ.get("AIGATE_POST_CHECK_RUN", "").strip().lower() != "false":
        unchanged = _unchanged_run(
            head_sha, outcome, title, summary, external_id=external_id
        )
        if unchanged is not None:
            print(
                f"ai-gate: the {CHECK_RUN_NAME} check-run {unchanged} already shows "
                f"this verdict; nothing posted.",
                file=sys.stderr,
            )
            return unchanged, True
    return (
        _post_gate_check(
            slug, head_sha, outcome, title, summary, external_id=external_id
        ),
        False,
    )


def _post_gate_check(
    slug: str,
    head_sha: str,
    outcome: Outcome,
    title: str,
    summary: str,
    *,
    external_id: str | None = None,
) -> int | None:
    """Post the gate's verdict as a check-run on the head commit (best effort).

    Returns the new check run's id, or ``None`` when nothing was posted. A
    ``GitHubError`` is logged, not raised; the exit code still reflects the
    decision. ``AIGATE_POST_CHECK_RUN=false`` (the action's ``post-check-run``
    input) skips it: the org-required workflow has no ``checks: write``, its
    job status is the gate, and the post only produced a misleading "could not
    post … 403" line on every run.
    """
    if os.environ.get("AIGATE_POST_CHECK_RUN", "").strip().lower() == "false":
        return None
    status, conclusion = _CHECK_STATE[outcome]
    try:
        kw = {"external_id": external_id} if external_id else {}
        run_id = github.post_check_run(
            slug, head_sha, CHECK_RUN_NAME, status, conclusion, title, summary, **kw
        )
    except github.GitHubError as exc:
        print(
            f"ai-gate: could not post the {CHECK_RUN_NAME} check-run — {exc}",
            file=sys.stderr,
        )
        return None
    return run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else None


def _post_gate_comment(
    slug: str,
    pr_number: int,
    head_sha: str,
    outcome: Outcome,
    title: str,
    summary: str,
    via_human_fallback: bool = False,
) -> None:
    """Create or update the single PR comment that explains the verdict.

    The check-run is easy to miss and some workflows cannot post one, so the
    reason also goes on the conversation. The comment is edited in place on
    each re-evaluation. A clean pass with no prior comment posts nothing.

    A human-fallback pass always posts, so it is not mistaken for a clean AI
    review. That comment names its commit and warns it can go stale, since
    nothing re-runs the gate when the AI review concludes later. Best effort:
    failures are logged, not raised.
    """
    try:
        comments = github.list_issue_comments(slug, pr_number)
    except github.GitHubError as exc:
        print(f"ai-gate: could not list comments — {exc}", file=sys.stderr)
        return
    # Only our own comment counts, or anyone could plant the marker and hijack
    # which comment gets edited. A PAT posts as a User, so match its login.
    # ``github.token`` and App tokens cannot read /user, so match any Bot.
    my_login = github.current_actor_login()
    existing_id = next(
        (
            c.get("id")
            for c in comments
            if GATE_COMMENT_MARKER in (c.get("body") or "")
            and (
                (c.get("user") or {}).get("login") == my_login
                if my_login is not None
                else (c.get("user") or {}).get("type") == "Bot"
            )
        ),
        None,
    )
    if outcome == SUCCESS and not via_human_fallback and existing_id is None:
        return
    body = f"{GATE_COMMENT_MARKER}\n### AI review gate — {title}\n\n{summary}"
    stamp = _evaluated_stamp(head_sha)
    if stamp and not via_human_fallback:
        body += f"\n\n<sub>{stamp}</sub>"
    if via_human_fallback:
        body += (
            f"\n\n_Evaluated at `{head_sha[:8]}`. This required workflow does "
            f"not re-run on its own once the AI review later concludes — check "
            f"the **Cursor Bugbot** check on this commit directly for its "
            f"current state._"
        )
    try:
        if existing_id is not None:
            try:
                github.update_issue_comment(slug, existing_id, body)
                return
            except github.GitHubError as exc:
                print(
                    f"ai-gate: could not update the existing gate comment ({exc}); creating a new one",
                    file=sys.stderr,
                )
        github.create_issue_comment(slug, pr_number, body)
    except github.GitHubError as exc:
        print(f"ai-gate: could not post the gate comment — {exc}", file=sys.stderr)


def cmd_identify(args: argparse.Namespace) -> int:
    slug = args.repo or github.repo_slug()
    if args.sha:
        sha = args.sha
    else:
        data = github.gh_json([f"repos/{slug}/pulls/{args.pr}"])
        assert isinstance(data, dict)
        sha = data["head"]["sha"]

    signals = github.signals_for(slug, sha)
    if not signals:
        print(f"No check runs on {slug}@{sha[:8]}.")
        return 0
    print(f"Check runs on {slug}@{sha[:8]}:")
    width = max(len(s.name) for s in signals)
    for s in sorted(signals, key=lambda s: s.name):
        print(
            f"  {s.name:<{width}}  app.slug={s.app_slug!r:<22} conclusion={s.conclusion!r}"
        )
    return 0


def cmd_observe(args: argparse.Namespace) -> int:
    """Print the would-be gate decision for a pull request. Never blocks."""
    slug = args.repo or github.repo_slug()
    try:
        pull = github.pull_ref(slug, args.pr)
    except github.GitHubError as exc:
        print(f"ai-gate observe: could not look up {slug}#{args.pr} — {exc}")
        return 0

    print(f"ai-gate observe — {slug}#{pull.number} (enforces nothing)")
    decision = evaluate(slug, pull, args.reviewer_login)
    for line in decision.summary.splitlines():
        print(f"  {line}")
    print(f"  would-be outcome: {decision.outcome.upper()} — {decision.title}")
    return 0  # observing never fails the run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aigate",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    g = sub.add_parser("gate", help="evaluate the gate for the triggering pull request")
    g.add_argument(
        "--reviewer-login",
        default=DEFAULT_REVIEWER_LOGIN,
        help=f"bot login that posts findings (default {DEFAULT_REVIEWER_LOGIN})",
    )
    g.add_argument(
        "--shadow",
        action="store_true",
        help=(
            f"evaluate but enforce nothing: post a neutral {SHADOW_CHECK_RUN_NAME!r} "
            "check with the would-be verdict and always exit 0"
        ),
    )
    g.set_defaults(func=cmd_gate)

    i = sub.add_parser(
        "identify", help="print the posting app of each check run on a PR"
    )
    i.add_argument("--repo", help="owner/name; defaults to GITHUB_REPOSITORY")
    src = i.add_mutually_exclusive_group(required=True)
    src.add_argument("--pr", type=int, help="pull request number")
    src.add_argument("--sha", help="commit SHA")
    i.set_defaults(func=cmd_identify)

    o = sub.add_parser(
        "observe",
        help="SHADOW: report the would-be gate decision for a PR (never blocks)",
    )
    o.add_argument("--repo", help="owner/name; defaults to GITHUB_REPOSITORY")
    o.add_argument("--pr", type=int, required=True, help="pull request number")
    o.add_argument(
        "--reviewer-login",
        default=DEFAULT_REVIEWER_LOGIN,
        help=f"bot login that posts findings (default {DEFAULT_REVIEWER_LOGIN})",
    )
    o.set_defaults(func=cmd_observe)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except github.GitHubError as exc:
        print(f"ai-gate: {exc}", file=sys.stderr)
        return 1
