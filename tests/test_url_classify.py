"""``teatree.url_classify`` — the single forge-classification + PR/MR-URL parser.

Consolidates the forge ``in``-check dispatch, the GitLab-MR ``(project, iid)``
splitters, and the second ``parse_pr_url`` that had drifted across the scanners
onto one home built on :func:`teatree.utils.url_slug.pr_ref_from_url`.
"""

import pytest

from teatree.url_classify import (
    Forge,
    find_forge_refs,
    find_forge_urls,
    find_merge_requests,
    forge_of,
    is_github_pr_url,
    is_gitlab_mr_url,
)

_GITHUB_PR = "https://github.com/souliane/teatree/pull/1573"
_GITHUB_PR_PLURAL = "https://github.com/souliane/teatree/pulls/1573"
_GITLAB_MR = "https://gitlab.com/acme/backend/-/merge_requests/42"
_GITLAB_NESTED = "https://gitlab.example.com/team/sub/api/-/merge_requests/7"
_ISSUE = "https://github.com/souliane/teatree/issues/1573"


class TestForgeOf:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (_GITHUB_PR, Forge.GITHUB),
            (_GITHUB_PR_PLURAL, Forge.GITHUB),
            (_GITLAB_MR, Forge.GITLAB),
            (_GITLAB_NESTED, Forge.GITLAB),
            (_ISSUE, Forge.UNKNOWN),
            ("", Forge.UNKNOWN),
            ("https://example.com/whatever", Forge.UNKNOWN),
        ],
    )
    def test_classifies_by_path_shape(self, url: str, expected: Forge) -> None:
        assert forge_of(url) is expected

    def test_predicates_match_classification(self) -> None:
        assert is_github_pr_url(_GITHUB_PR)
        assert not is_github_pr_url(_GITLAB_MR)
        assert is_gitlab_mr_url(_GITLAB_MR)
        assert not is_gitlab_mr_url(_GITHUB_PR)


class TestForgeReferences:
    @pytest.mark.parametrize("kind", ["issues", "work_items"])
    def test_finds_both_gitlab_issue_spellings_in_prose(self, kind: str) -> None:
        url = f"https://gitlab.com/acme/app/-/{kind}/256"
        assert find_forge_urls(f"See {url}.") == [url]

    def test_pr_subpath_and_trailing_slash_resolve_to_pr_url(self) -> None:
        pr = "https://github.com/o/r/pull/5"
        assert find_forge_refs(f"See {pr}/files and {pr}/") == [pr, pr]

    def test_keeps_member_fragments_and_trims_sentence_punctuation(self) -> None:
        member = f"{_ISSUE}#dream-gap=abc.123/dm"
        assert find_forge_refs(f"Review `{member}`: then {_ISSUE}#issuecomment-1.") == [
            member,
            f"{_ISSUE}#issuecomment-1",
        ]

    def test_gitlab_work_item_note_anchor_keeps_its_fragment(self) -> None:
        ref = "https://gitlab.com/acme/backend/-/work_items/42/#note_123"
        assert find_forge_refs(f"See {ref}.") == [ref]


class TestFindMergeRequests:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (f"Tell me once {_GITLAB_MR} is merged.", [("acme/backend", 42)]),
            (
                "Tell me once acme/backend!42 is merged, then team/sub/api!7.",
                [("acme/backend", 42), ("team/sub/api", 7)],
            ),
            (f"{_GITLAB_NESTED} and acme/backend!42", [("team/sub/api", 7), ("acme/backend", 42)]),
        ],
    )
    def test_names_each_merge_request_by_url_or_short_reference(
        self, text: str, expected: list[tuple[str, int]]
    ) -> None:
        assert find_merge_requests(text) == expected

    @pytest.mark.parametrize("text", ["see !42 and #7", "acme/backend!42x", _ISSUE, "a review is finished"])
    def test_names_nothing_that_is_not_a_merge_request_of_a_named_project(self, text: str) -> None:
        assert find_merge_requests(text) == []
