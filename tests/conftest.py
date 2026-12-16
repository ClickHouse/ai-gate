from __future__ import annotations

import pytest

from aigate import github

# Modules that exercise these lookups themselves, at the gh boundary.
_REAL_LOOKUPS = {"test_github", "test_attacks"}


@pytest.fixture(autouse=True)
def _review_is_this_pull_requests(request, mocker):
    """By default no base change and no other pull request on the head commit."""
    if request.module.__name__.rsplit(".", 1)[-1] in _REAL_LOOKUPS:
        return
    mocker.patch.object(github, "last_base_change", return_value=None)
    mocker.patch.object(github, "other_pulls_containing", return_value=[])
    mocker.patch.object(github, "merge_base_sha", return_value=None)


@pytest.fixture(autouse=True)
def _fresh_shared_commit_cache():
    github._shared_commit_cache.clear()


@pytest.fixture(autouse=True)
def _fresh_changed_paths_cache():
    github._changed_paths_cache.clear()


@pytest.fixture(autouse=True)
def _no_carry_reads_from_github(request, mocker):
    """The carry-over's reads never reach GitHub from a test: by default they
    fail, so no review is carried (a test that wants one supplies its reads)."""
    if request.module.__name__.rsplit(".", 1)[-1] in _REAL_LOOKUPS:
        return

    def unavailable(slug, *shared):
        raise github.GitHubError("carry reads are not available in this test")

    mocker.patch.object(github, "carry_reads", side_effect=unavailable)
    mocker.patch.object(github, "base_push_reads", side_effect=unavailable)
