"""A merge a person made on the forge records itself, who merged it, when and at which sha, and its ticket moves on."""

import contextlib
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.merge.forge_merge_record import ALSO_MERGED_KEY
from teatree.core.merge.partial_merge import MergedPrReading, PrLink, recorded_remainder
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import MergeVoid, PullRequest, Ticket
from teatree.core.models.carrier_freeze import carried_by_url
from teatree.loop.scanners.unaudited_merge import UnauditedMergeScanner
from tests._factory_merge import factory_sent_merge
from tests._stranded_fixtures import (
    Slot,
    push_jobs,
    record_checkout,
    record_open_merge_request,
    stand_no_worker_up,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import _owner_questions, _started

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
from teatree.started_tickets.sweep import sweep

_IID = 9
_SLUG = "example-group/example-product"
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_IID}"
_OTHER_HOST = "gitlab.example.test"
_MERGE_SHA = "c" * 40
_MERGED_AT = "2026-12-09T07:41:02.000Z"
_MERGER = "alice"


@contextlib.contextmanager
def _merged_by_a_person(head: str, *, reading: MergedPrReading | None = None) -> Generator[None]:
    """The forge: the branch's merge request was squash-merged at *head* by a person, its branch deleted.

    *reading* is what the merged request's description says the ticket's issue still needs; by default, nothing.
    The forge answers it only for that request's own address, so a hold read from any other request is unreadable.
    """

    def read_merged_pr_at(_ticket: Ticket, latest: tuple[str, object] | None) -> tuple[MergedPrReading, str]:
        if latest is None or latest[0] != _URL:
            return MergedPrReading(unreadable=f"no merged request at {latest}"), ""
        return reading if reading is not None else MergedPrReading(PrLink.CLOSING), _URL

    def lookup(repo: str, branch: str, *, state: str = "merged") -> dict[str, object] | None:
        del repo
        if state != "merged":
            return None
        return {
            "iid": _IID,
            "state": "merged",
            "source_branch": branch,
            "sha": head,
            "merge_commit_sha": None,
            "squash_commit_sha": _MERGE_SHA,
            "web_url": _URL,
            "merged_at": _MERGED_AT,
            "merged_by": {"username": _MERGER},
            "merge_user": {"username": _MERGER},
        }

    with (
        patch("teatree.forge_client.forge_merged_lookup.merged_request", side_effect=lookup),
        patch("teatree.core.merge.partial_merge.read_merged_pr_at", read_merged_pr_at),
    ):
        yield


def _swept(ticket: Ticket) -> None:
    assert [outcome for outcome in sweep() if outcome.ticket == ticket.pk]


@dataclass
class _MergedOnTheForge:
    """The forge the unaudited-merge scanner reads: one request, merged on the forge."""

    def list_merged_prs_since(self, *, repo: str, since: str) -> list[dict[str, object]]:
        del repo, since
        return [{"iid": _IID, "web_url": _URL}]

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        del slug, pr_id
        return PrMergeState(state="MERGED", merge_commit_oid=_MERGE_SHA, merged_by=_MERGER, merged_at=_MERGED_AT)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        del slug, pr_id
        return "a" * 40


def _owner_is_alerted() -> bool:
    """Whether the unaudited-merge scanner names this merge to the owner."""
    scanner = UnauditedMergeScanner(
        host=cast("CodeHostBackend", _MergedOnTheForge()), repos=(_SLUG,), overlay="t3-teatree", owner_logins=("owner",)
    )
    return any(signal.kind == "merge.unaudited" for signal in scanner.scan())


class TestAPersonsMergeOnTheForgeRecordsItselfAndTheTicketMovesOn(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        self.slot.delete_origin_branch_from_a_second_clone(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _assert_recorded_and_moved_on(self, ticket: Ticket) -> None:
        ticket.refresh_from_db()
        evidence = ticket.extra["forge_merge_evidence"]
        assert ticket.state == Ticket.State.MERGED
        assert (evidence["pr_id"], evidence["merged_sha"]) == (_IID, _MERGE_SHA)
        assert (evidence["merged_by"], evidence["merged_at"]) == (_MERGER, _MERGED_AT)
        assert push_jobs() == []
        assert _owner_questions() == []

    def test_a_request_the_factory_opened_and_a_person_merged_settles_its_ticket(self) -> None:
        ticket = stranded(self.slot, 890, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket, iid=_IID)

        with _merged_by_a_person(self.slot.local_head):
            _swept(ticket)

        self._assert_recorded_and_moved_on(ticket)
        assert PullRequest.objects.get(ticket=ticket, iid=str(_IID)).state == PullRequest.State.MERGED
        assert not _owner_is_alerted(), "a person's merge of the factory's own request is not the factory's merge"

    def test_a_request_a_person_opened_and_merged_is_settled_by_the_server_with_no_owner_card(self) -> None:
        ticket = stranded(self.slot, 891, Ticket.State.REVIEW_REQUESTED)

        with _merged_by_a_person(self.slot.local_head):
            _swept(ticket)

        self._assert_recorded_and_moved_on(ticket)
        assert carried_by_url(ticket) == _URL
        assert not PullRequest.objects.filter(ticket=ticket).exists()

    def test_only_a_merge_the_factory_itself_sent_reaches_the_owner_never_a_persons_hand_merge(self) -> None:
        ticket = stranded(self.slot, 900, Ticket.State.REVIEW_REQUESTED)

        with _merged_by_a_person(self.slot.local_head):
            _swept(ticket)

        ticket.refresh_from_db()
        assert carried_by_url(ticket) == _URL
        assert not _owner_is_alerted()
        factory_sent_merge(_SLUG, _IID)
        assert _owner_is_alerted(), "a merge the factory sent outside its keystone still reaches the owner"

    def test_a_merge_of_a_request_no_ticket_records_or_carries_is_outside_the_audit(self) -> None:
        assert not _owner_is_alerted()
        assert _owner_questions() == []

    def test_commits_past_the_merged_head_are_still_owed_their_push_and_nothing_is_settled(self) -> None:
        ticket = stranded(self.slot, 892, Ticket.State.REVIEW_REQUESTED)
        merged_head = self.slot.local_head
        self.slot.commit("after-the-merge")

        with _merged_by_a_person(merged_head):
            _swept(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert "forge_merge_evidence" not in (ticket.extra or {})
        assert len(push_jobs()) == 1

    def test_a_merge_that_leaves_an_item_of_the_issue_open_is_recorded_and_the_ticket_is_held(self) -> None:
        ticket = stranded(self.slot, 893, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket, iid=_IID)
        remainder = MergedPrReading(link=PrLink.NON_CLOSING, unmet=("Export the totals row",))

        with _merged_by_a_person(self.slot.local_head, reading=remainder):
            _swept(ticket)

        ticket.refresh_from_db()
        assert ticket.state != Ticket.State.MERGED
        assert ticket.extra["forge_merge_evidence"]["merged_by"] == _MERGER
        assert push_jobs() == []

    def test_a_request_a_person_opened_that_leaves_an_item_of_the_issue_open_holds_the_ticket(self) -> None:
        ticket = stranded(self.slot, 895, Ticket.State.REVIEW_REQUESTED)
        remainder = MergedPrReading(link=PrLink.NON_CLOSING, unmet=("Export the totals row",))

        with _merged_by_a_person(self.slot.local_head, reading=remainder):
            _swept(ticket)

        ticket.refresh_from_db()
        assert ticket.state != Ticket.State.MERGED
        held = recorded_remainder(ticket)
        assert held is not None
        assert (held["merged_pr"], held["unmet"]) == (f"{_SLUG}#{_IID}", ["Export the totals row"])
        assert ticket.extra["forge_merge_evidence"]["merged_by"] == _MERGER
        assert carried_by_url(ticket) == _URL
        assert push_jobs() == []

    def test_a_voided_merge_is_not_recorded_and_settles_nothing(self) -> None:
        ticket = stranded(self.slot, 894, Ticket.State.REVIEW_REQUESTED)
        MergeVoid.objects.create(
            host_kind="gitlab",
            slug="example-group/example-product",
            pr_id=_IID,
            pr_url=_URL,
            merged_sha=_MERGE_SHA,
            content_head=_MERGE_SHA,
            merge_base=_MERGE_SHA,
            default_branch="main",
            default_tip=_MERGE_SHA,
            changed_paths=[],
            evidence={"tickets": [], "kept": [], "pull_requests": [], "open_clears": []},
            reason="the history was rewritten",
            actor="alice",
        )

        with _merged_by_a_person(self.slot.local_head):
            _swept(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert "forge_merge_evidence" not in (ticket.extra or {})
        assert not PullRequest.objects.filter(ticket=ticket).exists()
        assert carried_by_url(ticket) == ""


def _request_url(repo: str, iid: int, *, host: str = "gitlab.com") -> str:
    return f"https://{host}/example-group/{repo}/-/merge_requests/{iid}"


@contextlib.contextmanager
def _merged_per_checkout(merged: dict[Path, tuple[str, int, str]], *, host: str = "gitlab.com") -> Generator[None]:
    """The forge at *host*: the request of each checkout path merged at its head, as ``path: (repo, iid, head)``."""

    def lookup(repo: str, branch: str, *, state: str = "merged") -> dict[str, object] | None:
        found = merged.get(Path(repo))
        if state != "merged" or found is None:
            return None
        project, iid, head = found
        return {
            "iid": iid,
            "state": "merged",
            "source_branch": branch,
            "sha": head,
            "squash_commit_sha": _MERGE_SHA,
            "web_url": _request_url(project, iid, host=host),
            "merged_at": _MERGED_AT,
            "merged_by": {"username": _MERGER},
        }

    with (
        patch("teatree.forge_client.forge_merged_lookup.merged_request", side_effect=lookup),
        patch(
            "teatree.core.merge.partial_merge.read_merged_pr_at",
            lambda _ticket, _latest: (MergedPrReading(PrLink.CLOSING), ""),
        ),
    ):
        yield


class TestEachMergeIsMatchedByItsOwnForgeProjectAndNumber(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slots(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.first = Slot.build(tmp_path, repo="example-product")
        self.second = Slot.build(tmp_path, repo="other-product")
        for name, slot in (("first", self.first), ("second", self.second)):
            (deleter_root := tmp_path / f"{name}-deleter").mkdir()
            slot.delete_origin_branch_from_a_second_clone(deleter_root)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _ticket(self, number: int, *, checkouts: tuple[tuple[Slot, str], ...]) -> Ticket:
        ticket = _started(number, state=Ticket.State.REVIEW_REQUESTED)
        for slot, repo in checkouts:
            record_checkout(ticket, slot, repo=repo)
        return ticket

    def _state_of(self, ticket: Ticket, repo: str, iid: int, *, host: str = "gitlab.com") -> str:
        return PullRequest.objects.get(ticket=ticket, url=_request_url(repo, iid, host=host)).state

    def test_the_merge_of_one_repositorys_request_never_settles_anothers_with_the_same_number(self) -> None:
        ticket = self._ticket(895, checkouts=((self.second, "other-product"),))
        record_open_merge_request(ticket, repo="example-product", iid=7)
        record_open_merge_request(ticket, repo="other-product", iid=7)

        with _merged_per_checkout({self.second.path: ("other-product", 7, self.second.local_head)}):
            _swept(ticket)

        ticket.refresh_from_db()
        assert self._state_of(ticket, "other-product", 7) == PullRequest.State.MERGED
        assert self._state_of(ticket, "example-product", 7) == PullRequest.State.OPEN
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_two_requests_merged_in_one_poll_are_both_recorded_and_the_ticket_settles(self) -> None:
        checkouts = ((self.first, "example-product"), (self.second, "other-product"))
        ticket = self._ticket(896, checkouts=checkouts)
        record_open_merge_request(ticket, repo="example-product", iid=7)
        record_open_merge_request(ticket, repo="other-product", iid=8)
        merged = {
            self.first.path: ("example-product", 7, self.first.local_head),
            self.second.path: ("other-product", 8, self.second.local_head),
        }

        with _merged_per_checkout(merged):
            _swept(ticket)

        ticket.refresh_from_db()
        assert self._state_of(ticket, "example-product", 7) == PullRequest.State.MERGED
        assert self._state_of(ticket, "other-product", 8) == PullRequest.State.MERGED
        assert ticket.state == Ticket.State.MERGED
        assert push_jobs() == []
        evidence = ticket.extra["forge_merge_evidence"]
        assert [(merge["pr_id"], merge["merged_by"]) for merge in evidence[ALSO_MERGED_KEY]] == [(8, _MERGER)]

    def test_the_same_project_and_number_on_another_forge_host_is_a_different_request(self) -> None:
        ticket = self._ticket(897, checkouts=((self.second, "other-product"),))
        for host in ("gitlab.com", _OTHER_HOST):
            PullRequest.objects.create(
                ticket=ticket,
                overlay="t3-teatree",
                url=_request_url("other-product", 7, host=host),
                repo="example-group/other-product",
                iid="7",
            )

        with _merged_per_checkout({self.second.path: ("other-product", 7, self.second.local_head)}, host=_OTHER_HOST):
            _swept(ticket)

        ticket.refresh_from_db()
        assert self._state_of(ticket, "other-product", 7, host=_OTHER_HOST) == PullRequest.State.MERGED
        assert self._state_of(ticket, "other-product", 7) == PullRequest.State.OPEN
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_request_another_ticket_owns_is_neither_recorded_nor_carried_here(self) -> None:
        ticket = self._ticket(898, checkouts=((self.second, "other-product"),))
        owner = _started(899, state=Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(owner, repo="other-product", iid=7)

        with _merged_per_checkout({self.second.path: ("other-product", 7, self.second.local_head)}):
            _swept(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert "forge_merge_evidence" not in (ticket.extra or {})
        assert carried_by_url(ticket) == ""
        assert self._state_of(owner, "other-product", 7) == PullRequest.State.OPEN
