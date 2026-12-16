"""Tests for the single-file loader (``.github/ai-gate.yml``)."""

from __future__ import annotations

import pytest

from aigate.gateconfig import approver_fork_mode, approver_risk_mode, load_gate_config
from aigate.reviewers import ConfigError


def test_absent_file_is_default_reviewer_and_no_policy() -> None:
    reviewers, policy = load_gate_config(None)
    assert reviewers == ["bugbot"]
    assert policy is None


def test_reviewers_only_leaves_the_simple_gate() -> None:
    reviewers, policy = load_gate_config("reviewers: [bugbot]\n")
    assert reviewers == ["bugbot"]
    assert policy is None


def test_policy_block_opts_into_the_strict_gate() -> None:
    reviewers, policy = load_gate_config(
        "policy:\n"
        "  escalation_paths:\n"
        '    - paths: ["auth/**"]\n'
        '      reviewers: "@example-org/prodsec"\n'
    )
    assert reviewers == ["bugbot"]  # default reviewer still applies
    assert policy is not None
    assert policy.escalation_reviewers_for("auth/login.py") == ("@example-org/prodsec",)


def test_empty_policy_map_opts_in_with_no_rules() -> None:
    _, policy = load_gate_config("policy: {}\n")
    assert policy is not None
    assert policy.escalation_paths == ()


def test_present_but_null_policy_is_an_error_not_a_silent_simple_gate() -> None:
    # A half-written `policy:` fails closed rather than dropping the policy.
    with pytest.raises(ConfigError):
        load_gate_config("policy:\n")


def test_unknown_top_level_key_is_rejected() -> None:
    # A policy key written at the top level instead of under `policy:`.
    with pytest.raises(ConfigError):
        load_gate_config("escalation_paths: []\n")


def test_empty_file_fails_closed() -> None:
    with pytest.raises(ConfigError):
        load_gate_config("")


def test_unknown_reviewer_fails_closed() -> None:
    with pytest.raises(ConfigError):
        load_gate_config("reviewers: [totallylegitbot]\n")


@pytest.mark.parametrize("mode", ["never", "cosign"])
def test_the_approver_section_is_read_for_the_approver_only(mode: str) -> None:
    text = f"reviewers: [bugbot]\napprover:\n  forks: {mode}\n"
    required, policy = load_gate_config(text)
    assert required == ["bugbot"] and policy is None  # the gate is unchanged
    assert approver_fork_mode(text) == mode


def test_no_approver_section_is_no_setting() -> None:
    assert approver_fork_mode(None) is None
    assert approver_fork_mode("reviewers: [bugbot]\n") is None
    assert approver_risk_mode(None) is None
    assert approver_risk_mode("reviewers: [bugbot]\n") is None


def test_risk_block_is_read_for_the_approver_only() -> None:
    text = "reviewers: [bugbot]\napprover:\n  risk: block\n"
    required, policy = load_gate_config(text)
    assert required == ["bugbot"] and policy is None  # the gate is unchanged
    assert approver_risk_mode(text) == "block"
    assert approver_fork_mode(text) is None  # forks may be left out now


def test_forks_and_risk_together() -> None:
    text = "approver:\n  forks: never\n  risk: block\n"
    load_gate_config(text)
    assert approver_fork_mode(text) == "never"
    assert approver_risk_mode(text) == "block"


@pytest.mark.parametrize(
    "section",
    [
        "approver:\n",
        "approver: {}\n",
        "approver: never\n",
        "approver:\n  forks: always\n",
        "approver:\n  forks: never\n  extra: 1\n",
        "approver:\n  risk: allow\n",
        "approver:\n  risk: true\n",
        "approver:\n  forks: never\n  risk: maybe\n",
    ],
)
def test_a_malformed_approver_section_fails_closed(section: str) -> None:
    with pytest.raises(ConfigError):
        load_gate_config(section)
    with pytest.raises(ConfigError):
        approver_fork_mode(section)
    with pytest.raises(ConfigError):
        approver_risk_mode(section)


def test_codeowners_mode_defaults_to_off() -> None:
    from aigate.gateconfig import codeowners_mode

    assert codeowners_mode(None) == "off"
    reviewers, policy = load_gate_config(None)
    assert reviewers == ["bugbot"] and policy is None
    assert codeowners_mode("reviewers: [bugbot]\n") == "off"
    # The new key must not turn the simple gate into a policy.
    reviewers, policy = load_gate_config("reviewers: [bugbot]\n")
    assert reviewers == ["bugbot"] and policy is None


def test_codeowners_require_human_is_opt_in_and_not_a_policy() -> None:
    from aigate.gateconfig import codeowners_mode

    text = "codeowners:\n  mode: require_human\n"
    reviewers, policy = load_gate_config(text)
    assert reviewers == ["bugbot"] and policy is None
    assert codeowners_mode(text) == "require_human"


def test_codeowners_off_is_explicit() -> None:
    from aigate.gateconfig import codeowners_mode

    text = "reviewers: [bugbot]\ncodeowners:\n  mode: off\n"
    reviewers, policy = load_gate_config(text)
    assert reviewers == ["bugbot"] and policy is None
    # Unquoted `off` is a YAML boolean. Quoted "off" is the string. Both count.
    assert codeowners_mode(text) == "off"
    quoted = 'codeowners:\n  mode: "off"\n'
    assert codeowners_mode(quoted) == "off"
    load_gate_config(quoted)


@pytest.mark.parametrize(
    "section",
    [
        "codeowners:\n",
        "codeowners: {}\n",
        "codeowners: require_human\n",
        "codeowners:\n  mode: always\n",
        "codeowners:\n  mode: require_human\n  teams: fail\n",
        "codeowners:\n  when: covered\n",
    ],
)
def test_a_malformed_codeowners_section_fails_closed(section: str) -> None:
    from aigate.gateconfig import codeowners_mode

    with pytest.raises(ConfigError):
        load_gate_config(section)
    with pytest.raises(ConfigError):
        codeowners_mode(section)
