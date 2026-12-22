"""The live-description read is None for every failure and for any answer about another PR, never an empty text."""

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from teatree.core.backend_protocols import PrMessage
from teatree.core.review.live_description import live_description_at

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from unittest.mock import MagicMock


_SLUG = "souliane/teatree"
_PR_ID = 4716
_GITLAB_URL = f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_OTHER_FORGE_URL = f"https://github.com/{_SLUG}/pull/{_PR_ID}"


def _query(message: PrMessage | Exception | None) -> "AbstractContextManager[MagicMock]":
    class _Query:
        @staticmethod
        def pr_message() -> PrMessage | None:
            if isinstance(message, Exception):
                raise message
            return message

    return patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", return_value=_Query())


class TestTheReadReportsWhatTheForgeServes:
    def test_the_description_body_is_returned_verbatim(self) -> None:
        with _query(PrMessage(title="fix: x", body="Closes #834\n", url=_GITLAB_URL)):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID, host_kind="gitlab") == "Closes #834\n"

    def test_an_empty_description_stays_empty(self) -> None:
        with _query(PrMessage(title="fix: x", body="", url=_GITLAB_URL)):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) == ""

    def test_a_query_the_merge_path_already_holds_is_used_instead_of_opening_another(self) -> None:
        class _Held:
            @staticmethod
            def pr_message() -> PrMessage:
                return PrMessage(title="fix: x", body="held read", url=_GITLAB_URL)

        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as opened:
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID, query=_Held()) == "held read"

        opened.assert_not_called()


class TestAFailedReadIsNeverAnEmptyDescription:
    def test_a_forge_that_did_not_answer_reads_as_none(self) -> None:
        with _query(None):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) is None

    def test_a_raising_backend_reads_as_none(self) -> None:
        with _query(RuntimeError("no backend provider is configured")):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) is None

    def test_a_timed_out_read_reads_as_none(self) -> None:
        with _query(TimeoutError("the forge did not answer in time")):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) is None


class TestTheAnswerMustBeAboutTheSamePullRequest:
    @pytest.mark.parametrize(
        "url",
        [
            f"https://gitlab.example.com/souliane/other-repo/-/merge_requests/{_PR_ID}",
            f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{_PR_ID + 1}",
            _OTHER_FORGE_URL,
            f"https://gitlab.example.com/{_SLUG}/-/issues/{_PR_ID}",
            "",
        ],
        ids=["another repository", "another number", "another forge", "not a merge request address", "no address"],
    )
    def test_an_answer_about_another_pull_request_does_not_count(self, url: str) -> None:
        with _query(PrMessage(title="fix: x", body="Closes #834\n", url=url)):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) is None

    def test_the_repository_is_compared_without_regard_to_case(self) -> None:
        with _query(
            PrMessage(
                title="fix: x",
                body="Closes #834\n",
                url=f"https://gitlab.example.com/Souliane/Teatree/-/merge_requests/{_PR_ID}",
            )
        ):
            assert live_description_at(slug=_SLUG, pr_id=_PR_ID) == "Closes #834\n"
