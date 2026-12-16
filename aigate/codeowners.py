"""Parse CODEOWNERS and decide whether a thread's resolver is an eligible owner.

Pure: the caller fetches CODEOWNERS from the base branch and resolves team
memberships.

Supports the common gitignore-style subset GitHub uses: a leading ``/``
anchors to the root, as does a slash inside the pattern; a trailing ``/``
matches a directory and its contents; ``*`` matches within one segment and
``**`` across segments. ``**/`` matches zero or more directories, so
``**/logs`` matches ``logs`` at the repository root, and a trailing ``/**``
matches that directory and everything under it. A pattern without a slash
matches in any directory.
A pattern whose last segment is a plain name (``/docs``) also matches what is
beneath it; one ending in a wildcard (``docs/*``) matches only direct
children. A trailing ``dir/`` matches what is inside that directory, not a
file named ``dir``. A backslash escapes the next character when it is a
space, ``#`` or ``*``: ``docs/My\\ File.md`` matches ``docs/My File.md``,
``\\#`` is not a comment, and ``\\*`` is a literal asterisk. The last
matching rule wins, including a rule with no owners, which leaves the path
unowned. GitHub has no section headers: a ``[Name]`` line is a pattern, not
a boundary, and it does not hand its owners to later rules or combine them
with an earlier match. Owners are kept as written (``@user``,
``@org/team`` or an email address; an email never matches a login).
Character classes are not supported.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache


@dataclass(frozen=True)
class Rule:
    pattern: str
    owners: tuple[str, ...]  # e.g. ("@alice", "@org/team"); () = unowned


# A backslash before one of these keeps the character literal: a space stays
# inside the pattern token, ``#`` does not start a comment, ``*`` is not a
# wildcard.
_LITERAL_ESCAPES = " #*"


def _strip_comment(raw: str) -> str:
    """Drop a trailing comment. An escaped ``#`` stays in the line."""
    i = 0
    while i < len(raw):
        if raw[i] == "\\" and i + 1 < len(raw) and raw[i + 1] in _LITERAL_ESCAPES:
            i += 2
            continue
        if raw[i] == "#":
            return raw[:i]
        i += 1
    return raw


def _segment_has_wildcard(segment: str) -> bool:
    """True when ``segment`` has an unescaped ``*`` or ``?``."""
    i = 0
    while i < len(segment):
        if (
            segment[i] == "\\"
            and i + 1 < len(segment)
            and segment[i + 1] in _LITERAL_ESCAPES
        ):
            i += 2
            continue
        if segment[i] in "*?":
            return True
        i += 1
    return False


def _tokens(line: str) -> list[str]:
    """Split on whitespace, keeping a backslash-escaped space inside a token.

    GitHub writes a path that contains a space as ``docs/My\\ File.md``.
    ``str.split`` would end the pattern at that space and read ``File.md`` as
    an owner, so the real path would match no rule.
    """
    tokens: list[str] = []
    buf: list[str] = []
    i, n = 0, len(line)
    while i < n:
        if line[i] == "\\" and i + 1 < n and line[i + 1] == " ":
            buf.append("\\ ")
            i += 2
            continue
        if line[i].isspace():
            if buf:
                tokens.append("".join(buf))
                buf.clear()
            i += 1
            continue
        buf.append(line[i])
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def parse(text: str) -> list[Rule]:
    """Parse CODEOWNERS text into rules, in file order.

    A ``[Section]`` line is not special. GitHub does not have sections, so
    the line is one more pattern. The approver floor uses these owners to
    decide who may be approved, and combining sections would count someone
    GitHub does not.
    """
    rules: list[Rule] = []
    for raw in text.splitlines():
        line = _strip_comment(raw).strip()
        if not line:
            continue
        parts = _tokens(line)
        # Kept even without owners: a later ownerless (or email-only) line
        # still wins over an earlier one for the paths it matches.
        rules.append(Rule(pattern=parts[0], owners=tuple(parts[1:])))
    return rules


@cache
def _compile(pattern: str) -> re.Pattern[str]:
    p = pattern
    anchored = p.startswith("/")
    if anchored:
        p = p[1:]
    dir_only = p.endswith("/")
    if dir_only:
        p = p[:-1]

    out: list[str] = []
    i, n = 0, len(p)
    while i < n:
        # ``\ ``, ``\#`` and ``\*`` are literal. Unescape before ``re.escape``
        # and before the wildcard scan, which would otherwise look for a
        # backslash or treat ``\*`` as ``*``.
        if p[i] == "\\" and i + 1 < n and p[i + 1] in _LITERAL_ESCAPES:
            out.append(re.escape(p[i + 1]))
            i += 2
            continue
        # ``**/`` is zero or more directories, including none: compiling it as
        # ``.*/`` would require a slash and miss a root path such as ``logs/foo``
        # under ``**/logs/``. A trailing ``/**`` matches the directory itself
        # and everything beneath it. Same translation as tiers._compile.
        if p[i:] == "/**":
            out.append("(?:/.*)?")
            i = n
        elif p[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif p[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif p[i] == "*":
            out.append("[^/]*")
            i += 1
        elif p[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(p[i]))
            i += 1
    body = "".join(out)

    # A pattern with no internal slash matches in any directory.
    prefix = "" if anchored or "/" in p else "(?:.*/)?"
    # A trailing ``dir/`` matches only what is inside it (``/.+``), not a file
    # named ``dir``. A plain last segment (``/docs``) also matches itself and
    # everything beneath it; ``docs/*`` matches only direct children.
    last = p.rsplit("/", 1)[-1]
    if dir_only:
        suffix = "/.+"
    elif not _segment_has_wildcard(last):
        suffix = "(?:/.*)?"
    else:
        suffix = ""
    return re.compile("^" + prefix + body + suffix + "$")


def _matches(pattern: str, path: str) -> bool:
    return _compile(pattern).match(path) is not None


def owners_for_path(rules: list[Rule], path: str) -> tuple[str, ...]:
    """Return the owners of ``path`` under GitHub's last-matching-rule-wins semantics."""
    winner: tuple[str, ...] = ()
    for rule in rules:
        if _matches(rule.pattern, path):
            winner = rule.owners
    return winner


def covered_paths(
    rules: list[Rule], paths: list[str] | tuple[str, ...]
) -> tuple[str, ...]:
    """Paths whose winning rule names at least one owner.

    A path no rule matches, or whose last matching rule lists nobody, is not
    covered: GitHub does not request a code owner for it. A team handle and an
    email address both count as owners. This does not resolve team membership.
    """
    return tuple(path for path in paths if owners_for_path(rules, path))


def is_eligible_resolver(
    owners: tuple[str, ...],
    resolver_login: str,
    resolver_team_slugs: frozenset[str],
) -> bool:
    """Return True if ``resolver_login`` is one of ``owners``, directly or via a team.

    ``resolver_team_slugs`` is the set of ``org/team`` slugs the resolver
    belongs to.
    """
    for owner in owners:
        handle = owner.lstrip("@")
        if "/" in handle:
            if handle.lower() in {t.lower() for t in resolver_team_slugs}:
                return True
        elif handle.lower() == resolver_login.lower():
            return True
    return False
