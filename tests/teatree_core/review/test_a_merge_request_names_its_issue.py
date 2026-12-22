"""The opener writes the line that names the ticket's issue, once, whatever the run's own text says or leaves out."""

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.test import TestCase

from teatree.core.merge.partial_merge import MergedPrReading, PrLink
from teatree.core.models import Ticket
from teatree.core.review.branch_change import BranchChange, BranchCommit
from teatree.core.review.mr_text import MrText, TextRequest, hook_text, ship_text
from teatree.core.review.mr_text_record import WrittenText
from teatree.utils.pr_ref import PrRef
from tests.teatree_core.conftest import CommandOverlay

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

REPOSITORY = "acme/shop"
REMOTE = f"https://github.com/{REPOSITORY}.git"
ISSUE = f"https://github.com/{REPOSITORY}/issues/6144"
#: The body a run wrote for a pull request that was merged without its issue being named anywhere.
RUNS_BODY = "## What\n- Adds docs/smoke/SMOKE_RUBRIC.md, one row per check.\n\n## Why\n- The smoke issue asks for it."
TRACKER = "acme/tracker"
ELSEWHERE = f"https://github.com/{TRACKER}/issues/12"


def _proven_private(*repositories: str) -> AbstractContextManager[object]:
    def is_public(repository: str, _forge: str) -> bool:
        return repository.removeprefix("github.com/") not in repositories

    return patch("teatree.core.gates.privacy_gate.target_is_public", side_effect=is_public)


class _Opened(TestCase):
    def setUp(self) -> None:
        self.overlay = cast("OverlayBase", CommandOverlay())
        commit = BranchCommit("docs: record the rubric")
        self.change = BranchChange("dev/smoke", "origin/main", commits=(commit,), paths=("docs/smoke/SMOKE_RUBRIC.md",))
        for name, answer in {
            "git.remote_url": REMOTE,
            "git.remote_slug": REPOSITORY,
            "read_change": self.change,
        }.items():
            self.enterContext(patch(f"teatree.core.review.mr_text.{name}", return_value=answer))
        self.enterContext(patch("teatree.core.review.mr_text.append_gate_notice", side_effect=lambda text, _repo: text))

    def described(
        self,
        body: str,
        *,
        issue: str = ISSUE,
        closes: bool = True,
        banned: Sequence[str] = (),
        opener: Callable[[TextRequest], MrText] = ship_text,
    ) -> str:
        ticket, _ = Ticket.objects.get_or_create(overlay="test", role=Ticket.Role.AUTHOR, issue_url=issue)
        request = TextRequest("/checkout", "dev/smoke", ticket, self.overlay, closes)
        written = WrittenText("docs: record the rubric", body, head="") if body else None
        with (
            patch.object(WrittenText, "covering", return_value=written),
            patch("teatree.core.review.mr_text.get_overlay_publish_gates", return_value=list(banned)),
        ):
            return opener(request).description


class TestTheOpenerNamesTheIssue(_Opened):
    def test_a_text_that_leaves_the_issue_out_gets_the_line_that_closes_it(self) -> None:
        description = self.described(RUNS_BODY)

        assert description.splitlines()[-1] == "Fixes #6144"
        assert description.count("6144") == 1

    def test_the_merge_then_reads_the_pull_request_as_the_issues_own(self) -> None:
        ticket = Ticket(role=Ticket.Role.AUTHOR, issue_url=ISSUE)
        request = PrRef(REPOSITORY, 6146, "github", host="github.com")

        assert MergedPrReading.parse(RUNS_BODY, ticket, request=request).link is PrLink.NONE
        assert MergedPrReading.parse(self.described(RUNS_BODY), ticket, request=request).link is PrLink.CLOSING

    def test_where_the_merge_does_not_close_the_issue_the_line_only_names_it(self) -> None:
        assert self.described(RUNS_BODY, closes=False).splitlines()[-1] == "Relates to #6144"

    def test_a_namespace_that_bans_closing_lines_still_gets_the_issue_named(self) -> None:
        assert self.described(RUNS_BODY, banned=["acme/*"]).splitlines()[-1] == "Relates to #6144"

    def test_an_issue_in_another_repository_is_named_by_its_link(self) -> None:
        for private in ((), (TRACKER, REPOSITORY)):
            with self.subTest(private=private), _proven_private(*private):
                assert self.described(RUNS_BODY, issue=ELSEWHERE).splitlines()[-1] == f"Relates to {ELSEWHERE}"

    def test_a_private_repositorys_issue_is_not_named_where_others_may_read_it(self) -> None:
        with _proven_private(TRACKER):
            assert TRACKER not in self.described(RUNS_BODY, issue=ELSEWHERE)

    def test_the_hooks_own_text_names_it_too(self) -> None:
        assert self.described("", opener=hook_text).count("6144") == 1


class TestAnIssueAlreadyNamedIsLeftAlone(_Opened):
    def test_no_second_line_is_added(self) -> None:
        for said in ("Fixes #6144", "Relates-to #6144", f"See {ISSUE} for the rows.", f"Closes {REPOSITORY}#6144"):
            with self.subTest(said=said):
                description = self.described(f"{RUNS_BODY}\n\n{said}")
                assert description.count("6144") == 1

    def test_a_number_that_only_begins_like_the_issues_is_no_mention(self) -> None:
        assert self.described(f"{RUNS_BODY}\n\nSee #61440.").splitlines()[-1] == "Fixes #6144"

    def test_a_ticket_without_a_forge_issue_gets_no_line(self) -> None:
        description = self.described(RUNS_BODY, issue="auto:dev/smoke")

        assert "Fixes" not in description
        assert "Relates to" not in description
