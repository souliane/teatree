import logging

import pytest

from teatree.core.review.gitlab_head_pipeline import select_head_pipeline, with_merged_sources

_TRAIN = {"id": 3, "status": "canceled", "sha": "c" * 40, "source": "merge_train"}
_OLDER = {"id": 2, "status": "success", "sha": "b" * 40, "source": "push"}


def test_an_unnamed_head_cannot_select_a_pipeline() -> None:
    assert select_head_pipeline([_TRAIN, _OLDER], "", slug="org/repo", pr_id=1) is None


def test_a_named_head_with_only_train_and_older_pipelines_has_no_pipeline_of_its_own() -> None:
    assert select_head_pipeline([_TRAIN, _OLDER], "a" * 40, slug="org/repo", pr_id=1) is None


def test_an_unmatched_head_is_reported_once_however_often_it_is_listed(caplog: pytest.LogCaptureFixture) -> None:
    head = "d" * 40
    with caplog.at_level(logging.INFO, logger="teatree.core.review.gitlab_head_pipeline"):
        for _ in range(3):
            select_head_pipeline([_OLDER], head, slug="org/repo", pr_id=9)

    assert [r.levelno for r in caplog.records if head in r.getMessage()] == [logging.INFO]


def _merged_result(sha: str) -> dict[str, object]:
    return {
        "id": 5,
        "status": "success",
        "sha": sha,
        "ref": "refs/merge-requests/1/merge",
        "source": "merge_request_event",
    }


def test_a_merged_results_pipeline_speaks_for_the_head_it_merged() -> None:
    head, merged = "e" * 40, "f" * 40
    pipelines = with_merged_sources([_merged_result(merged)], lambda sha: ["0" * 40, head] if sha == merged else None)

    assert select_head_pipeline(pipelines, head, slug="org/repo", pr_id=1) == {
        **_merged_result(merged),
        "merged_source_sha": head,
    }


def test_a_merged_results_pipeline_of_an_older_head_does_not_speak_for_a_newer_one() -> None:
    merged = "9" * 40
    pipelines = with_merged_sources([_merged_result(merged)], lambda _sha: ["0" * 40, "8" * 40])

    assert select_head_pipeline(pipelines, "7" * 40, slug="org/repo", pr_id=1) is None


def test_an_unreadable_merge_commit_waits_and_is_read_again_on_the_next_listing() -> None:
    head, merged = "6" * 40, "5" * 40

    unread = with_merged_sources([_merged_result(merged)], lambda _sha: None)
    assert select_head_pipeline(unread, head, slug="org/repo", pr_id=1) is None

    read = with_merged_sources([_merged_result(merged)], lambda _sha: ["0" * 40, head])
    assert select_head_pipeline(read, head, slug="org/repo", pr_id=1) is not None


def test_a_train_pipeline_is_never_read_as_the_head_pipeline() -> None:
    head, train_sha = "4" * 40, "3" * 40
    train = {"id": 6, "status": "success", "sha": train_sha, "ref": "refs/merge-requests/1/train"}

    assert (
        select_head_pipeline(with_merged_sources([train], lambda _sha: ["0" * 40, head]), head, slug="o/r", pr_id=1)
        is None
    )


@pytest.mark.parametrize(
    "unreadable",
    [None, {"id": 9}, {"id": 9, "sha": None}, _merged_result("f" * 40)],
)
def test_a_newer_unreadable_candidate_blocks_an_older_success(unreadable: object) -> None:
    head = str(_OLDER["sha"])

    assert select_head_pipeline([unreadable, _OLDER], head, slug="org/repo", pr_id=1) is None
