"""Tests for the pure CODEOWNERS parser and owner-eligibility check."""

from __future__ import annotations

from aigate.codeowners import (
    covered_paths,
    is_eligible_resolver,
    owners_for_path,
    parse,
)

SAMPLE = """
# comment
*                       @example-org/eng
/infra/                 @example-org/security
*.tf                    @example-org/security @alice
docs/                   @bob
services/auth/**        @example-org/appsec
"""


def test_parse_skips_comments_and_blanks() -> None:
    rules = parse(SAMPLE)
    assert len(rules) == 5
    assert rules[0].pattern == "*"
    assert rules[0].owners == ("@example-org/eng",)


def test_last_matching_rule_wins() -> None:
    rules = parse(SAMPLE)
    # matches "*" and "*.tf"; the later *.tf wins.
    owners = owners_for_path(rules, "main.tf")
    assert owners == ("@example-org/security", "@alice")


def test_anchored_directory_pattern() -> None:
    rules = parse(SAMPLE)
    # A non-.tf file under /infra/ matches "*" then "/infra/"; the latter wins.
    assert owners_for_path(rules, "infra/github/config.yaml") == (
        "@example-org/security",
    )


def test_later_extension_rule_overrides_an_earlier_dir_rule() -> None:
    # GitHub semantics: *.tf comes after /infra/, so it wins for .tf files.
    rules = parse(SAMPLE)
    assert owners_for_path(rules, "infra/github/main.tf") == (
        "@example-org/security",
        "@alice",
    )


def test_double_star_crosses_directories() -> None:
    rules = parse(SAMPLE)
    assert owners_for_path(rules, "services/auth/jwt/verify.py") == (
        "@example-org/appsec",
    )


def test_double_star_slash_matches_zero_directories_as_the_only_rule() -> None:
    # ``**/`` is zero or more directories. These patterns are the only rule, so
    # a miss would leave the path with no owner. GitHub owns each of these.
    cases = (
        ("**/logs/", "logs/foo"),
        ("**/logs/", "a/logs/foo"),
        ("src/**/*.py", "src/main.py"),
        ("src/**/*.py", "src/pkg/main.py"),
        ("**/*.py", "main.py"),
        ("**/*.py", "pkg/main.py"),
    )
    for pattern, path in cases:
        rules = parse(f"{pattern} @alice\n")
        assert owners_for_path(rules, path) == ("@alice",)
        assert covered_paths(rules, [path]) == (path,)


def test_a_trailing_slash_does_not_match_a_file_of_that_name() -> None:
    rules = parse("docs/ @alice\n")
    assert owners_for_path(rules, "docs") == ()
    assert owners_for_path(rules, "docs/readme.md") == ("@alice",)
    assert owners_for_path(rules, "docs/a/b.md") == ("@alice",)
    assert covered_paths(rules, ["docs", "docs/readme.md"]) == ("docs/readme.md",)


def test_interior_double_star_matches_zero_one_and_more_directories() -> None:
    rules = parse("a/**/b @alice\n")
    for path in ("a/b", "a/x/b", "a/x/y/b"):
        assert owners_for_path(rules, path) == ("@alice",)
        assert covered_paths(rules, [path]) == (path,)
    assert owners_for_path(rules, "a/x/c") == ()


def test_an_escaped_hash_is_not_a_comment() -> None:
    rules = parse("docs/\\#notes.md @alice\n")
    assert rules[0].pattern == "docs/\\#notes.md"
    assert rules[0].owners == ("@alice",)
    assert owners_for_path(rules, "docs/#notes.md") == ("@alice",)
    assert covered_paths(rules, ["docs/#notes.md"]) == ("docs/#notes.md",)


def test_an_escaped_star_is_literal() -> None:
    rules = parse("docs/\\*.md @alice\n")
    assert owners_for_path(rules, "docs/*.md") == ("@alice",)
    assert owners_for_path(rules, "docs/readme.md") == ()
    assert covered_paths(rules, ["docs/*.md"]) == ("docs/*.md",)


def test_an_escaped_space_is_part_of_the_pattern() -> None:
    # The only rule. Splitting on the escaped space would leave the path
    # with no owner.
    rules = parse("docs/My\\ File.md @alice @bob\n")
    assert rules[0].pattern == "docs/My\\ File.md"
    assert rules[0].owners == ("@alice", "@bob")
    assert owners_for_path(rules, "docs/My File.md") == ("@alice", "@bob")
    assert covered_paths(rules, ["docs/My File.md"]) == ("docs/My File.md",)


def test_double_star_slash_does_not_cover_a_different_path() -> None:
    assert owners_for_path(parse("**/logs/ @alice\n"), "log/foo") == ()
    assert owners_for_path(parse("src/**/*.py @alice\n"), "lib/main.py") == ()
    assert owners_for_path(parse("**/*.py @alice\n"), "main.ts") == ()


def test_unmatched_path_gets_catch_all() -> None:
    rules = parse(SAMPLE)
    assert owners_for_path(rules, "README") == ("@example-org/eng",)


def test_direct_user_owner_is_eligible() -> None:
    assert is_eligible_resolver(
        ("@alice", "@example-org/security"), "alice", frozenset()
    )


def test_team_owner_requires_membership() -> None:
    owners = ("@example-org/security",)
    assert not is_eligible_resolver(owners, "carol", frozenset())
    assert is_eligible_resolver(owners, "carol", frozenset({"example-org/security"}))


def test_eligibility_is_case_insensitive() -> None:
    assert is_eligible_resolver(("@Alice",), "alice", frozenset())
    assert is_eligible_resolver(
        ("@Example-Org/Security",), "x", frozenset({"example-org/security"})
    )


def test_non_owner_is_not_eligible() -> None:
    assert not is_eligible_resolver(("@alice",), "mallory", frozenset())


# --- GitHub's semantics the approver's code-owner check relies on (review R6) --


def test_a_trailing_wildcard_matches_direct_children_only() -> None:
    rules = parse(".github/* @alice\n")
    assert owners_for_path(rules, ".github/dependabot.yml") == ("@alice",)
    assert owners_for_path(rules, ".github/workflows/deploy.yml") == ()


def test_a_plain_directory_name_matches_beneath_it() -> None:
    rules = parse("/.github @alice\n/docs/ @bob\n")
    assert owners_for_path(rules, ".github/workflows/x.yml") == ("@alice",)
    assert owners_for_path(rules, "docs/a/b.md") == ("@bob",)


def test_a_later_ownerless_line_unowns_the_path() -> None:
    rules = parse("* @alice\n.github/workflows/deploy.yml\n")
    assert owners_for_path(rules, ".github/workflows/deploy.yml") == ()
    assert owners_for_path(rules, "src/a.py") == ("@alice",)


def test_a_later_email_owner_wins_and_matches_no_login() -> None:
    rules = parse("* @alice\n/.github/ ops@example.com\n")
    owners = owners_for_path(rules, ".github/workflows/x.yml")
    assert owners == ("ops@example.com",)
    assert not is_eligible_resolver(owners, "alice", frozenset())


def test_covered_paths_are_those_whose_winning_rule_names_an_owner() -> None:
    rules = parse("* @org/eng\ndocs/\n")
    assert covered_paths(rules, ["src/a.py", "docs/readme.md"]) == ("src/a.py",)


def test_a_team_owner_covers_a_path_without_a_membership_lookup() -> None:
    # Coverage is the text of CODEOWNERS. Resolving @org/team is a separate
    # question, and this helper does not ask it.
    rules = parse("/db/migrations/ @runreveal/engineering\n")
    assert covered_paths(rules, ["db/migrations/001.sql"]) == ("db/migrations/001.sql",)


def test_an_email_owner_covers_a_path() -> None:
    rules = parse("* ops@example.com\n")
    assert covered_paths(rules, ["README"]) == ("README",)


def test_no_rules_and_an_unmatched_path_cover_nothing() -> None:
    assert covered_paths([], ["a.py"]) == ()
    assert covered_paths(parse("/db/ @alice\n"), ["README.md"]) == ()


def test_a_bracket_line_does_not_add_owners_github_would_not() -> None:
    # GitHub has no sections. Treating ``[Security]`` as one would union
    # ``@alice`` onto ``infra/secrets/x``, and the approver floor would then
    # count Alice as an owner of that path.
    secrets = parse("* @alice\n[Security]\n/infra/secrets/ @org/prodsec\n")
    assert owners_for_path(secrets, "infra/secrets/x") == ("@org/prodsec",)
    # A header's trailing owners are not defaults for a later ownerless rule.
    infra = parse("[Docs] @docs-team\n/infra/\n")
    assert owners_for_path(infra, "infra/foo") == ()
    assert covered_paths(infra, ["infra/foo"]) == ()
    # The bracket line is not a boundary: a later ownerless rule still clears
    # the earlier owner for the paths that rule matches.
    cleared = parse("* @platform\n[Generated]\n/generated/\n")
    assert owners_for_path(cleared, "generated/out.go") == ()
    assert owners_for_path(cleared, "src/main.go") == ("@platform",)
