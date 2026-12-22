"""The owner hears each kind of reason a hold's findings were not posted once, so a later lasting kind is told too."""

from collections.abc import Callable
from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.core.models import ReviewVerdict
from teatree.core.review.verdict_findings_notice import tell_owner_of_hold
from teatree.core.review.verdict_findings_publish import FindingsPublishError, publish_on_record
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError
from teatree.utils.run import CommandFailedError

_UNREADABLE = "the state of org/repo#7 could not be read: nothing is posted on it until it reads open"
_NO_HOST = "no code-host backend resolved for org/repo#7 — the findings cannot reach the PR"
_PR_URL = "https://gitlab.com/org/repo/-/merge_requests/7"
_REFUSED = "the forge refused the findings review on org/repo#7"
_GITLAB_NOTES = "https://gitlab.com/api/v4/projects/1/merge_requests/7/notes"
_GITHUB_REVIEWS = "https://api.github.com/repos/org/repo/pulls/7/reviews"


def _caused[Failure: Exception](failure: Failure, cause: Exception) -> Failure:
    failure.__cause__ = cause
    return failure


def _gitlab_refusal(status: int) -> FindingsPublishError:
    request = httpx.Request("POST", _GITLAB_NOTES)
    answer = httpx.HTTPStatusError(f"{status}", request=request, response=httpx.Response(status, request=request))
    return _caused(FindingsPublishError(f"{_REFUSED}: {answer}"), answer)


def _github_refusal(status: int) -> FindingsPublishError:
    answer = CommandFailedError(["POST", _GITHUB_REVIEWS], 1, "", f"GitHub API: HTTP {status}: request id={status}")
    return _caused(FindingsPublishError(f"{_REFUSED}: {answer}"), answer)


def _github_unreachable(failure: httpx.TransportError) -> CommandFailedError:
    detail = f"GitHub API: {type(failure).__name__}: {failure}"
    return _caused(CommandFailedError(["POST", _GITHUB_REVIEWS], 1, "", detail), failure)


_FORGE_REFUSALS: tuple[Callable[[int], FindingsPublishError], ...] = (_gitlab_refusal, _github_refusal)


class TestEachKindIsToldOnce(TestCase):
    def setUp(self) -> None:
        self.verdict = ReviewVerdict.objects.create(
            slug="org/repo",
            pr_id=7,
            reviewed_sha="a" * 40,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity="cold-reviewer",
            findings=[{"severity": "blocker", "summary": "unbounded loop"}],
            blast_class="logic",
            gh_verify_result="green",
        )
        self.told: dict[str, str] = {}
        self.enterContext(patch("teatree.core.notify.notify_user", side_effect=self._deliver_once))

    def _deliver_once(self, text: str, *, idempotency_key: str, **_options: object) -> None:
        self.told.setdefault(idempotency_key, text)

    def _withheld(self, reason: str) -> None:
        tell_owner_of_hold(self.verdict, f"Findings were NOT posted: {reason}", state="withheld", refusal=reason)

    def _publish_failing_with(self, failure: Exception) -> None:
        with (
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
            patch("teatree.core.review.verdict_findings_publish.publish_verdict_findings", side_effect=failure),
        ):
            publish_on_record(self.verdict, include_nits=False)

    def test_a_brief_unreadable_state_leaves_the_lasting_reason_to_be_told(self) -> None:
        self._withheld(_UNREADABLE)
        self._withheld(_NO_HOST)

        assert [text.splitlines()[0] for text in self.told.values()] == [
            f"Findings were NOT posted: {_UNREADABLE}",
            f"Findings were NOT posted: {_NO_HOST}",
        ]

    def test_the_same_reason_is_told_once(self) -> None:
        self._withheld(_NO_HOST)
        self._withheld(f"{_NO_HOST}\n")

        assert len(self.told) == 1

    def test_a_403_then_a_422_on_the_review_are_each_told(self) -> None:
        for refusal in _FORGE_REFUSALS:
            with self.subTest(forge=refusal.__name__):
                self.told.clear()
                self._publish_failing_with(refusal(403))
                self._publish_failing_with(refusal(422))

                assert len(self.told) == 2

    def test_a_502_then_a_503_on_the_review_are_told_once(self) -> None:
        for refusal in _FORGE_REFUSALS:
            with self.subTest(forge=refusal.__name__):
                self.told.clear()
                self._publish_failing_with(refusal(502))
                self._publish_failing_with(refusal(503))

                assert len(self.told) == 1

    def test_an_unreadable_token_and_an_unreadable_merge_request_are_each_told(self) -> None:
        self._publish_failing_with(MergeRequestUnreadableError(_PR_URL, "token"))
        self._publish_failing_with(MergeRequestUnreadableError(_PR_URL, "merge request"))

        assert len(self.told) == 2

    def test_a_connection_error_or_timeout_with_other_text_is_told_once_and_a_new_kind_is_told(self) -> None:
        self._publish_failing_with(_github_unreachable(httpx.ReadError("connection reset at 09:41:07")))
        self._publish_failing_with(_github_unreachable(httpx.ReadError("connection reset at 09:41:52")))
        self._publish_failing_with(
            _caused(FindingsPublishError("could not read the threads on org/repo#7"), httpx.ReadTimeout("timed out"))
        )
        self._publish_failing_with(
            FindingsPublishError("could not read the live head of org/repo#7 — findings withheld")
        )

        assert len(self.told) == 2
