"""A branch whose own merge request merged is not pushed again; any other branch of the ticket is."""

from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core.models import PullRequest, Ticket
from teatree.forge_client.forge_merged_lookup import MergedRead, MergedRequest
from teatree.started_tickets import publish
from teatree.utils.env import RUN_TASK_ENV
from tests._stranded_fixtures import BRANCH, OpenMergeRequest, Slot, record_open_merge_request, stranded
from tests.teatree_core._self_review_helpers import completed_self_review

_LOOKUPS = "teatree.forge_client.forge_merged_lookup"


def _merged_row(iid: int, *, project: str = "example-group/example-product", host: str = "gitlab.com") -> MergedRequest:
    return {
        "iid": iid,
        "state": "merged",
        "source_branch": BRANCH,
        "sha": "d" * 40,
        "web_url": f"https://{host}/{project}/-/merge_requests/{iid}",
    }


class TestAPushOfABranchWhoseMergeRequestMerged(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        monkeypatch.setattr(publish, "READ_BACK_PAUSE_SECONDS", 0.0)
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)

    def _recorded_for_the_branch(self, ticket: Ticket, *, state: str = PullRequest.State.OPEN) -> PullRequest:
        row = record_open_merge_request(ticket)
        PullRequest.objects.filter(pk=row.pk).update(state=state)
        ticket.merge_extra(merge_into_dicts={"pr_url_by_branch": {BRANCH: row.url}})
        row.refresh_from_db()
        return row

    def _publish(self, ticket: Ticket, merged: MergedRead | None = None) -> str:
        with (
            OpenMergeRequest().served(),
            patch(f"{_LOOKUPS}.merged_request", return_value=None),
            patch(f"{_LOOKUPS}.read_merged_request", return_value=merged or MergedRead()),
        ):
            try:
                call_command("started_tickets", "publish", str(ticket.pk), stdout=StringIO())
            except CommandError as refused:
                return str(refused)
        return ""

    def test_a_push_onto_the_deleted_branch_of_its_merged_merge_request_is_refused_naming_why(self) -> None:
        ticket = stranded(self.slot, 953, Ticket.State.MERGED)
        row = self._recorded_for_the_branch(ticket, state=PullRequest.State.MERGED)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)

        refusal = self._publish(ticket)

        assert f"{BRANCH}: {row.url} merged, so {BRANCH} is not pushed again" in refusal
        assert not self.slot.has_origin_branch

    def test_a_merge_the_factory_has_not_seen_yet_refuses_the_push_and_settles_its_merge_request(self) -> None:
        ticket = stranded(self.slot, 954, Ticket.State.REVIEW_REQUESTED)
        row = self._recorded_for_the_branch(ticket)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)

        refusal = self._publish(ticket, MergedRead(row=_merged_row(58)))

        assert f"{row.url} merged and the remote no longer holds {BRANCH}" in refusal
        assert not self.slot.has_origin_branch
        row.refresh_from_db()
        assert row.state == PullRequest.State.MERGED

    def test_a_deleted_branch_whose_merge_cannot_be_read_is_not_pushed(self) -> None:
        ticket = stranded(self.slot, 955, Ticket.State.REVIEW_REQUESTED)
        self._recorded_for_the_branch(ticket)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)

        refusal = self._publish(ticket, MergedRead(failure="the forge answered 502"))

        assert "merged could not be read: the forge answered 502" in refusal
        assert not self.slot.has_origin_branch

    def test_an_older_merged_merge_request_of_the_same_branch_does_not_stop_the_open_one(self) -> None:
        ticket = stranded(self.slot, 956, Ticket.State.REVIEW_REQUESTED)
        self._recorded_for_the_branch(ticket)
        completed_self_review(ticket, "merge_safe", reviewed_sha=self.slot.local_head)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)

        assert self._publish(ticket, MergedRead(row=_merged_row(7000))) == ""
        assert self.slot.origin_head == self.slot.local_head

    def test_a_merged_request_of_the_same_number_in_another_project_does_not_stop_the_push(self) -> None:
        ticket = stranded(self.slot, 959, Ticket.State.REVIEW_REQUESTED)
        row = self._recorded_for_the_branch(ticket)
        completed_self_review(ticket, "merge_safe", reviewed_sha=self.slot.local_head)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)
        other_project = _merged_row(58, project="example-group/example-client")

        assert self._publish(ticket, MergedRead(row=other_project)) == ""
        assert self.slot.origin_head == self.slot.local_head
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN

    def test_a_merged_request_of_the_same_project_and_number_on_another_host_does_not_stop_the_push(self) -> None:
        ticket = stranded(self.slot, 960, Ticket.State.REVIEW_REQUESTED)
        row = self._recorded_for_the_branch(ticket)
        completed_self_review(ticket, "merge_safe", reviewed_sha=self.slot.local_head)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)
        other_host = _merged_row(58, host="gitlab.example.test")

        assert self._publish(ticket, MergedRead(row=other_host)) == ""
        assert self.slot.origin_head == self.slot.local_head
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN

    def test_a_follow_up_after_the_ticket_reopened_over_its_merged_merge_request_is_pushed(self) -> None:
        ticket = stranded(self.slot, 957, Ticket.State.MERGED)
        self._recorded_for_the_branch(ticket, state=PullRequest.State.MERGED)
        ticket.reopen_for_followup()
        ticket.save()

        assert self._publish(ticket) == ""
        assert self.slot.origin_head == self.slot.local_head

    def test_the_first_push_of_a_second_repository_after_the_first_one_merged_is_pushed(self) -> None:
        ticket = stranded(self.slot, 958, Ticket.State.REVIEW_REQUESTED)
        first = record_open_merge_request(ticket, repo="example-client", iid=7871)
        PullRequest.objects.filter(pk=first.pk).update(state=PullRequest.State.MERGED)
        ticket.merge_extra(merge_into_dicts={"pr_url_by_branch": {"factory/680-client": first.url}})

        assert self._publish(ticket) == ""
        assert self.slot.origin_head == self.slot.local_head
