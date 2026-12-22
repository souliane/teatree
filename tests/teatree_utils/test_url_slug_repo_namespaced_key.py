"""``repo_namespaced_key`` — collision-free ``<repo-slug>#<issue-number>``.

A bare numeric issue IID collides across repos (``acme-eng/tracker#42`` vs
``acme-product#42``); the repo-namespaced key never does, since the full
repo path is part of it. Issue-only by design — a GitLab MR/issue in the
same project uses a separate numbering sequence, so a PR/MR path must
never feed this key (see the module docstring on the issue-only regexes).
"""

import pytest

from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL, repo_namespaced_key


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme-eng/widgets/issues/42", "acme-eng/widgets#42"),
        ("https://github.com/acme-eng/widgets/issues/42/", "acme-eng/widgets#42"),
        ("https://gitlab.com/group/sub/project/-/issues/7", "group/sub/project#7"),
        ("https://gitlab.example.com/team/api/-/work_items/9", "team/api#9"),
    ],
)
def test_parses_known_issue_urls(url: str, expected: str) -> None:
    assert repo_namespaced_key(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        # PR/MR paths never feed the key — a GitLab MR and an issue in the
        # same project share no numbering sequence, so treating them the
        # same way risks a genuine collision.
        "https://github.com/acme-eng/widgets/pull/42",
        "https://gitlab.com/group/project/-/merge_requests/42",
        "https://example.com/issues/1",
        "not-a-url",
        "694",
        "",
    ],
)
def test_returns_empty_for_non_issue_or_unrecognised_urls(url: str) -> None:
    assert repo_namespaced_key(url) == ""


def test_different_repos_sharing_an_issue_number_never_collide() -> None:
    first = repo_namespaced_key("https://github.com/acme-eng/tracker/issues/12")
    second = repo_namespaced_key("https://github.com/acme-product/repo/issues/12")
    assert first != second
    assert first == "acme-eng/tracker#12"
    assert second == "acme-product/repo#12"


def test_a_url_fragment_disambiguates_synthetic_umbrella_tickets() -> None:
    """A URL fragment keeps synthetic umbrella tickets from colliding.

    Synthetic loop tickets anchor on ONE umbrella issue and disambiguate solely
    via a fragment (``#directive=`` vs ``#directive-impl=`` vs
    ``#outer-loop-experiment=``). The key must honour it, or they collapse to the
    umbrella key and collide on the ``Ticket`` unique constraint.
    """
    umbrella = SYNTHETIC_LOOP_UMBRELLA_URL
    interpret = repo_namespaced_key(f"{umbrella}#directive=5")
    implement = repo_namespaced_key(f"{umbrella}#directive-impl=5")
    experiment = repo_namespaced_key(f"{umbrella}#outer-loop-experiment=7")
    assert interpret == "factory/loop#1#directive=5"
    assert implement == "factory/loop#1#directive-impl=5"
    assert experiment == "factory/loop#1#outer-loop-experiment=7"
    assert len({interpret, implement, experiment}) == 3


def test_a_bare_issue_url_without_a_fragment_is_unchanged() -> None:
    """A real issue with no fragment is untouched by the fragment-awareness.

    The common case — a real issue with no fragment — is untouched by the
    fragment-awareness added for the umbrella-ticket collision.
    """
    assert repo_namespaced_key("https://github.com/acme-eng/widgets/issues/42") == "acme-eng/widgets#42"


def test_a_pr_shaped_url_has_no_key() -> None:
    assert repo_namespaced_key("https://github.com/acme-eng/widgets/pull/42") == ""
