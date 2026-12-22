import pytest

from teatree.core.modelkit.forge_merge_state import MergeConflictState, PrMergeState


def test_merge_state_defaults_keep_an_unreadable_state_unknown() -> None:
    state = PrMergeState(state="", merge_commit_oid="")
    assert state.conflict is MergeConflictState.UNKNOWN
    assert (state.merged_by, state.merged_at, state.is_merged) == ("", "", False)


def test_merged_state_accepts_case_insensitive_forge_spelling() -> None:
    assert PrMergeState(state="merged", merge_commit_oid="a" * 40).is_merged


@pytest.mark.parametrize(
    ("state", "sha", "expected"),
    [
        (PrMergeState(state="MERGED", merge_commit_oid="", raw_merge_commit_oid="a" * 40), "A" * 40, True),
        (PrMergeState(state="MERGED", merge_commit_oid="", squash_commit_oid="b" * 40), "b" * 40, True),
        (PrMergeState(state="MERGED", merge_commit_oid="a" * 40), "c" * 40, False),
        (PrMergeState(state="MERGED", merge_commit_oid=""), "", False),
        (PrMergeState(state="OPEN", merge_commit_oid="a" * 40), "a" * 40, False),
    ],
    ids=["a raw merge commit, any case", "a squash commit", "another sha", "no sha at all", "not merged"],
)
def test_a_merge_state_names_only_the_commits_a_merge_landed(state: PrMergeState, sha: str, *, expected: bool) -> None:
    assert state.has_merge_commit(sha) is expected


@pytest.mark.parametrize(
    ("state", "sha", "expected"),
    [
        (
            PrMergeState(state="MERGED", merge_commit_oid="", raw_merge_commit_oid="a" * 40, merged_by=" Alice "),
            "A" * 40,
            "Alice",
        ),
        (
            PrMergeState(state="MERGED", merge_commit_oid="", squash_commit_oid="b" * 40, merged_by="alice"),
            "b" * 40,
            "alice",
        ),
        (PrMergeState(state="MERGED", merge_commit_oid="a" * 40, merged_by="alice"), "a" * 40, ""),
        (PrMergeState(state="MERGED", merge_commit_oid="", raw_merge_commit_oid="a" * 40), "a" * 40, ""),
        (PrMergeState(state="MERGED", merge_commit_oid="", raw_merge_commit_oid="a" * 40, merged_by="alice"), "", ""),
        (
            PrMergeState(state="OPEN", merge_commit_oid="", raw_merge_commit_oid="a" * 40, merged_by="alice"),
            "a" * 40,
            "",
        ),
    ],
    ids=[
        "a raw merge commit, any case",
        "a squash commit",
        "only the head stand-in",
        "no merger named",
        "no sha at all",
        "not merged",
    ],
)
def test_a_merger_is_named_only_for_a_commit_the_merge_itself_made(
    state: PrMergeState, sha: str, expected: str
) -> None:
    assert state.merger_at(sha) == expected
