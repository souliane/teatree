"""The admin's standing yes: an issue an admin labelled, or one assigned to admins alone once checked, starts."""

import datetime as dt
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import connection
from django.utils import timezone

from teatree.core.answering.admin_message_start import StartStatus
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake import ticket_assessment, ticket_assessment_facts
from teatree.core.intake import ticket_start_approval as start_approval_module
from teatree.core.intake.ticket_assessment_facts import AssessmentFacts, FactsRead, MergeRequestFact
from teatree.core.intake.ticket_start_approval import sweep as start_card_sweep
from teatree.core.models import ConfigSetting, DeferredQuestion, Task, Ticket
from teatree.core.models.ticket_start_record import StartCard, StartSource, start_approval
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict, stored_verdict
from teatree.core.overlay_loader import get_overlay
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets.ended_wait import keep_held
from teatree.ticket_intake import intake_start_gate as gate
from teatree.types import RawAPIDict
from tests._label_events_kit import (
    COLLEAGUE,
    OWNER,
    assignment_history,
    assignment_note,
    label_event,
    label_history,
    registry,
)
from tests._source_activity_kit import factory_logins_declared
from tests._start_card_kit import start_card
from tests.teatree_mcp.test_ticket_start import _ChatCase

pytestmark = [pytest.mark.django_db, pytest.mark.real_start_gate, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_GO = "go-ahead"
_ISSUE = "https://gitlab.com/example-group/tooling/billingapi/-/issues/{}"


class _AnsweringForge:
    """A forge that answers every read the check before asking makes: the issue as listed, nothing that names it."""

    def __init__(self, *labels: str, related_refused: bool = False) -> None:
        self.labels = labels
        self.related_refused = related_refused

    def get_issue(self, url: str) -> RawAPIDict:
        return _issue(int(url.rsplit("/", 1)[-1]), *self.labels)

    def list_issue_comments(self, *, issue_url: str) -> list[RawAPIDict]:
        return []

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        if self.related_refused:
            raise httpx.ConnectError(issue_url)
        return []

    def list_issue_links(self, *, issue_url: str) -> list[RawAPIDict]:
        return []

    def compare_branch(self, *, repo: str, branch: str) -> RawAPIDict:
        return {"exists": False}


def _forge_answers(monkeypatch: pytest.MonkeyPatch, forge: _AnsweringForge) -> None:
    provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: forge)
    monkeypatch.setattr(ticket_assessment_facts, "get_backend_provider", lambda: provider)


@pytest.fixture(autouse=True)
def _the_forge_answers_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    _forge_answers(monkeypatch, _AnsweringForge())


@pytest.fixture(autouse=True)
def _standing_label(db: None) -> None:
    ConfigSetting.objects.set_value("standing_start_label", _GO)


@pytest.fixture(autouse=True)
def _room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    with (
        patch("teatree.core.admission.measured_runtime.recorded_count", return_value=3),
        patch.object(gate, "close_issue_not_planned", return_value=""),
    ):
        yield


def _issue(iid: int, *labels: str) -> RawAPIDict:
    return {
        "web_url": _ISSUE.format(iid),
        "title": f"Safari export button change {iid}",
        "description": "The export button on the report page does nothing in Safari.",
        "state": "opened",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-02T00:00:00Z",
        "author": {"username": _BOT},
        "labels": ["backend", *labels],
        "assignees": [{"username": _BOT}],
    }


def _added_by(handle: str, *, event_id: int = 2) -> dict:
    return label_event("add", handle, label=_GO, event_id=event_id, at=f"2026-10-0{event_id}T00:00:00Z")


def _scan_and_persist(issue: RawAPIDict, *events: dict) -> None:
    with assignment_history([]), label_history([label_event("add", _BOT), *events]):
        _scan(issue)


def _scan(issue: RawAPIDict) -> None:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = [issue]
    scanner = IssueIntakeScanner(
        host=host,
        overlay_name=FACTORY_OVERLAY,
        readback_enabled=False,
        can_claim=True,
    )
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", "vm-box"),
        factory_logins_declared({"gitlab.com": [_BOT]}),
    ):
        persist_agent_actions(dispatch(scanner.scan()))


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=gate.START_PREFIX))


def _approval(ticket: Ticket) -> dict[str, str]:
    approval = start_approval(ticket)
    assert approval is not None
    return approval


@contextmanager
def _forge_reads_at_depth(issue: RawAPIDict, *events: dict) -> Generator[list[int]]:
    """Each forge read (the issue, its label history) records how many transactions were open around it."""
    depths: list[int] = []

    def read_issue(_url: str) -> RawAPIDict:
        depths.append(len(connection.atomic_blocks))
        return issue

    def label_events(_request: httpx.Request) -> httpx.Response:
        depths.append(len(connection.atomic_blocks))
        return httpx.Response(200, json=list(events))

    with patch("teatree.ticket_intake.standing_start.read_issue", side_effect=read_issue), label_history(label_events):
        yield depths


class TestStandingStart:
    def test_an_issue_an_admin_labelled_starts_with_no_card(self) -> None:
        _scan_and_persist(_issue(1, _GO), _added_by(OWNER))

        ticket = Ticket.objects.get(issue_url=_ISSUE.format(1))
        assert _cards() == []
        assert _approval(ticket)["source"] == StartSource.STANDING_YES
        assert _approval(ticket)["by"] == f"gitlab:{OWNER} applied {_GO}; standing yes"
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()

    @pytest.mark.parametrize(
        "events",
        [
            pytest.param((_added_by(COLLEAGUE),), id="added-by-a-colleague"),
            pytest.param((_added_by(_BOT),), id="added-by-the-factory-account-registered-as-an-admin"),
            pytest.param(
                (
                    _added_by(OWNER),
                    label_event("remove", OWNER, label=_GO, event_id=3),
                    _added_by(COLLEAGUE, event_id=4),
                ),
                id="removed-then-added-again-by-a-colleague",
            ),
            pytest.param((), id="no-event-adds-it"),
        ],
    )
    def test_the_standing_yes_counts_only_when_an_admin_applied_the_label(self, events: tuple[dict, ...]) -> None:
        Operator.objects.create(gitlab_handle=_BOT, role="admin", slack_id="U0BOT")
        with patch("teatree.source_activity.actors.declared_identities_for_url", return_value=(_BOT,)):
            _scan_and_persist(_issue(2, _GO), *events)

        ticket = Ticket.objects.get(issue_url=_ISSUE.format(2))
        assert start_approval(ticket) is None
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_an_unlabelled_issue_and_an_empty_setting_start_nothing_on_the_label(self) -> None:
        _scan_and_persist(_issue(4), _added_by(OWNER))
        ConfigSetting.objects.set_value("standing_start_label", "")
        _scan_and_persist(_issue(5, _GO), _added_by(OWNER))

        assert [start_approval(ticket) for ticket in Ticket.objects.all()] == [None, None]

    def test_a_held_ticket_an_admin_labelled_starts_on_the_sweep_and_its_pending_card_is_withdrawn(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=_ISSUE.format(6), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )
        with patch("teatree.ticket_intake.standing_start.read_issue", return_value=_issue(6)):
            start_card_sweep()
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket))
        Ticket.objects.filter(pk=ticket.pk).update(extra={})

        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_issue(6, _GO)),
            label_history([_added_by(OWNER)]),
        ):
            start_card_sweep()

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert _approval(ticket)["source"] == StartSource.STANDING_YES
        assert card.dismissed_at is not None
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()


def _assigned_to(iid: int, *handles: str) -> RawAPIDict:
    return {**_issue(iid), "assignees": [{"username": handle} for handle in handles]}


def _found_already_done(ticket: Ticket, *, key: str, facts: object) -> None:
    proof = tuple(ticket.repos or ())
    record_verdict(ticket, WantedVerdict(verdict="ALREADY_DONE", still_needed="no", key=key, proof_repositories=proof))


def _assigned_to_the_owner(url: str) -> RawAPIDict:
    return _assigned_to(int(url.rsplit("/", 1)[-1]), OWNER)


def _with_merged_work(read: Callable[[Ticket], FactsRead]) -> Callable[[Ticket], FactsRead]:
    merged = MergeRequestFact(
        url="https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/8",
        title="Make the export button work in Safari",
        state="merged",
        author=COLLEAGUE,
        repo="example-group/tooling/billingapi",
        closes=True,
    )

    def reads(ticket: Ticket) -> FactsRead:
        found = read(ticket)
        return replace(found, facts=cast("AssessmentFacts", {**found.facts, "related_merge_requests": [merged]}))

    return reads


def _switch_standing_start_assigned_on() -> None:
    ConfigSetting.objects.set_value("standing_start_assigned", value=True)


class TestStandingStartOfAnIssueAssignedToAdminsAlone:
    def _swept(self, iid: int, *assignees: str, assigned_by: str = COLLEAGUE) -> Ticket:
        ticket = Ticket.objects.create(
            issue_url=_ISSUE.format(iid), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )
        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_assigned_to(iid, *assignees)),
            assignment_history([assignment_note(assignees[0], by=assigned_by)]),
        ):
            start_card_sweep()
        ticket.refresh_from_db()
        return ticket

    @staticmethod
    def _swept_again(ticket: Ticket, *assignees: str) -> None:
        iid = int(ticket.issue_url.rsplit("/", 1)[-1])
        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_assigned_to(iid, *assignees)),
            assignment_history([assignment_note(assignees[0], by=COLLEAGUE)]),
        ):
            start_card_sweep()
        ticket.refresh_from_db()

    @staticmethod
    def _asked(ticket: Ticket) -> bool:
        return DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket)).exists()

    def test_it_starts_with_no_card_once_its_check_finds_nothing_against_it(self) -> None:
        _switch_standing_start_assigned_on()

        ticket = self._swept(30, OWNER)

        assert (self._asked(ticket), _approval(ticket)["source"]) == (False, StartSource.STANDING_ASSIGNED)
        assert _approval(ticket)["by"].startswith(f"gitlab:{COLLEAGUE} assigned {OWNER};")
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_a_pending_start_card_of_another_ticket_does_not_hold_it_back(self) -> None:
        _switch_standing_start_assigned_on()
        held = self._swept(35, COLLEAGUE)

        ticket = self._swept(36, OWNER)

        assert (self._asked(held), self._asked(ticket)) == (True, False)
        assert _approval(ticket)["source"] == StartSource.STANDING_ASSIGNED

    def test_one_free_intake_seat_starts_one_admin_assigned_ticket_per_pass(self) -> None:
        _switch_standing_start_assigned_on()
        first = Ticket.objects.create(
            issue_url=_ISSUE.format(40), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )
        second = Ticket.objects.create(
            issue_url=_ISSUE.format(41), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )

        def one_seat_less_per_start() -> int:
            return 1 - Ticket.objects.filter(pk__in=(first.pk, second.pk), extra__has_key="start_approval").count()

        with (
            patch.object(start_approval_module, "free_start_seats", side_effect=one_seat_less_per_start),
            patch("teatree.ticket_intake.standing_start.read_issue", side_effect=_assigned_to_the_owner),
            assignment_history([assignment_note(OWNER, by=COLLEAGUE)]),
        ):
            start_card_sweep()

        for ticket in (first, second):
            ticket.refresh_from_db()
        assert [start_approval(ticket) is not None for ticket in (first, second)].count(True) == 1

    def test_a_ticket_no_admin_holds_is_not_checked_past_a_pending_start_card(self) -> None:
        _switch_standing_start_assigned_on()
        self._swept(42, COLLEAGUE)

        later = self._swept(43, COLLEAGUE)

        assert (self._asked(later), stored_verdict(later)) == (False, None)

    def test_a_ticket_whose_start_card_is_out_starts_once_the_standing_yes_covers_it(self) -> None:
        ticket = self._swept(44, OWNER)
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket))
        _switch_standing_start_assigned_on()

        self._swept_again(ticket, OWNER)

        card.refresh_from_db()
        assert (_approval(ticket)["source"], card.dismissed_at is not None) == (StartSource.STANDING_ASSIGNED, True)

    def test_a_ticket_whose_start_card_was_dismissed_on_the_same_facts_does_not_start_on_the_standing_yes(
        self,
    ) -> None:
        ticket = self._swept(48, OWNER)
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket))
        DeferredQuestion.objects.filter(pk=card.pk).update(dismissed_at=timezone.now() - dt.timedelta(hours=25))
        _switch_standing_start_assigned_on()

        self._swept_again(ticket, OWNER)

        assert start_approval(ticket) is None
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_with_the_setting_off_the_check_reads_the_issue_no_second_time(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=_ISSUE.format(45), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )

        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_assigned_to(45, OWNER)) as reads,
            assignment_history([assignment_note(OWNER, by=COLLEAGUE)]),
        ):
            start_card_sweep()

        assert (reads.call_count, self._asked(ticket)) == (1, True)

    def test_an_issue_whose_work_a_merged_request_holds_is_not_started(self) -> None:
        _switch_standing_start_assigned_on()

        with patch.object(ticket_assessment, "read_facts", _with_merged_work(ticket_assessment.read_facts)):
            ticket = self._swept(46, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)

    def test_a_ticket_started_on_an_admins_assignment_stays_the_factorys_once_its_dated_wait_ends(self) -> None:
        _switch_standing_start_assigned_on()
        ticket = self._swept(47, OWNER)

        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_assigned_to(47, OWNER)),
            assignment_history([assignment_note(OWNER, by=COLLEAGUE)]),
        ):
            held = keep_held(ticket, issue_open=True, issue_closed=False)

        assert (_approval(ticket)["source"], held) == (StartSource.STANDING_ASSIGNED, "")

    def test_an_unread_list_of_related_requests_holds_the_start_and_asks_its_card(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch_standing_start_assigned_on()
        _forge_answers(monkeypatch, _AnsweringForge(related_refused=True))

        ticket = self._swept(51, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)

    def test_a_check_that_answers_on_a_later_pass_starts_it_with_no_card(self) -> None:
        _switch_standing_start_assigned_on()
        runs: list[str] = []

        def running(_ticket: Ticket, *, key: str, facts: object) -> None:
            runs.append(key)

        with patch.object(ticket_assessment, "_dispatch", running):
            ticket = self._swept(52, OWNER)
        assert (self._asked(ticket), start_approval(ticket)) == (False, None)
        record_verdict(ticket, WantedVerdict(verdict="WORK", still_needed="yes", key=runs[-1]))

        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_assigned_to(52, OWNER)) as reads,
            assignment_history([assignment_note(OWNER, by=COLLEAGUE)]),
        ):
            start_card_sweep()

        ticket.refresh_from_db()
        assert (self._asked(ticket), _approval(ticket)["source"]) == (False, StartSource.STANDING_ASSIGNED)
        assert reads.call_count == 1

    def test_a_not_now_answer_is_asked_again_and_never_overridden_by_the_standing_yes(self) -> None:
        ticket = self._swept(53, OWNER)
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket))
        a_day_ago = timezone.now() - dt.timedelta(hours=25)
        DeferredQuestion.objects.filter(pk=card.pk).update(
            answer_text="not now",
            answered_at=a_day_ago,
            applied_at=a_day_ago,
            evidence={**card.evidence, start_approval_module.NOT_NOW_KEY: a_day_ago.isoformat()},
        )
        _switch_standing_start_assigned_on()

        self._swept_again(ticket, OWNER)
        self._swept_again(ticket, OWNER)

        cards = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket)).order_by("pk")
        assert ([row.is_pending for row in cards], start_approval(ticket)) == ([False, True], None)

    def test_a_held_ticket_whose_issue_now_carries_an_exclude_label_is_neither_started_nor_asked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch_standing_start_assigned_on()
        monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "exclude_labels", ["Status::on hold"])
        _forge_answers(monkeypatch, _AnsweringForge("status:: on  hold"))

        ticket = self._swept(55, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (False, None)
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_a_pending_start_card_is_withdrawn_once_its_issue_carries_an_exclude_label(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "exclude_labels", ["Status::on hold"])
        ticket = self._swept(56, OWNER)
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket))
        _forge_answers(monkeypatch, _AnsweringForge("STATUS::On Hold"))

        self._swept_again(ticket, OWNER)

        card.refresh_from_db()
        assert (card.is_pending, start_approval(ticket)) == (False, None)

    def test_one_with_no_recorded_repository_is_neither_started_nor_asked(self) -> None:
        _switch_standing_start_assigned_on()
        ticket = Ticket.objects.create(issue_url=_ISSUE.format(54), overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

        self._swept_again(ticket, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (False, None)

    def test_with_the_setting_off_it_still_asks_its_card(self) -> None:
        ticket = self._swept(31, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)

    def test_one_its_check_finds_already_done_is_not_started_and_asks_its_card(self) -> None:
        _switch_standing_start_assigned_on()

        with patch.object(ticket_assessment, "_dispatch", _found_already_done):
            ticket = self._swept(32, OWNER)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)

    def test_a_start_check_alone_starts_nothing_on_an_issue_neither_assigned_to_an_admin_nor_labelled(self) -> None:
        _switch_standing_start_assigned_on()

        ticket = self._swept(34, COLLEAGUE)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_one_a_colleague_also_holds_is_not_started_and_asks_its_card(self) -> None:
        _switch_standing_start_assigned_on()

        ticket = self._swept(33, OWNER, COLLEAGUE)

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)

    def test_one_assigned_by_somebody_no_operator_record_names_is_not_started(self) -> None:
        _switch_standing_start_assigned_on()

        ticket = self._swept(37, OWNER, assigned_by="a-stranger")

        assert (self._asked(ticket), start_approval(ticket)) == (True, None)


class TestNoForgeReadRunsInsideATransaction:
    def test_on_intake(self) -> None:
        baseline = len(connection.atomic_blocks)
        with _forge_reads_at_depth(_issue(12, _GO), label_event("add", _BOT), _added_by(OWNER)) as depths:
            _scan(_issue(12, _GO))

        assert _approval(Ticket.objects.get(issue_url=_ISSUE.format(12)))["source"] == StartSource.STANDING_YES
        assert set(depths) == {baseline}

    def test_on_an_admins_yes_on_the_intake_card(self) -> None:
        card = start_card(_issue(13, _GO), requester=_BOT)
        assert card.apply_answer("start", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        baseline = len(connection.atomic_blocks)

        with _forge_reads_at_depth(_issue(13, _GO), _added_by(COLLEAGUE)) as depths:
            assert gate.apply_answers() == 1

        ticket = Ticket.objects.get(issue_url=_ISSUE.format(13))
        assert _approval(ticket)["source"] == StartSource.CARD
        assert set(depths) <= {baseline}

    def test_on_the_start_card_sweep(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=_ISSUE.format(14), repos=["app"], overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )
        baseline = len(connection.atomic_blocks)

        with _forge_reads_at_depth(_issue(14, _GO), _added_by(OWNER)) as depths:
            start_card_sweep()

        assert _approval(Ticket.objects.get(pk=ticket.pk))["source"] == StartSource.STANDING_YES
        assert set(depths) == {baseline}

    def test_the_sweep_reads_no_issue_for_a_ticket_with_no_gitlab_link(self) -> None:
        ticket = Ticket.objects.create(issue_url="", overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

        with _forge_reads_at_depth(_issue(15, _GO)) as depths:
            start_card_sweep()

        assert (depths, "standing_yes_read_at" in Ticket.objects.get(pk=ticket.pk).extra) == ([], False)


class TestTheAdminsStartDoor(_ChatCase):
    def setUp(self) -> None:
        super().setUp()
        registry(OWNER, COLLEAGUE)

    def _start(self, url: str, issue: RawAPIDict, *, applier: str = OWNER) -> dict:
        task, _ts = self._message(f"start {url}")
        with (
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=issue),
            label_history([_added_by(applier)]),
        ):
            [outcome] = self._call(self._register(task), [url])
        return outcome

    def _starts(self, iid: int, applier: str) -> None:
        url = _ISSUE.format(iid)

        outcome = self._start(url, _issue(iid, _GO), applier=applier)

        assert outcome["status"] == StartStatus.STARTED, outcome
        ticket = Ticket.objects.get(issue_url=url)
        assert _approval(ticket)["source"] == StartSource.ADMIN_MESSAGE

    def test_an_issue_an_admin_labelled_starts_through_the_door(self) -> None:
        self._starts(7, OWNER)

    def test_an_issue_a_colleague_labelled_starts_through_the_door(self) -> None:
        self._starts(10, COLLEAGUE)

    def test_a_labelled_ticket_the_door_starts(self) -> None:
        url = _ISSUE.format(11)
        ticket = Ticket.objects.create(issue_url=url, overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

        outcome = self._start(url, _issue(11, _GO), applier=COLLEAGUE)

        assert outcome["status"] == StartStatus.STARTED, outcome
        ticket.refresh_from_db()
        assert _approval(ticket)["source"] == StartSource.ADMIN_MESSAGE

    def test_no_forge_read_runs_inside_a_transaction_on_the_door(self) -> None:
        url = _ISSUE.format(16)
        task, _ts = self._message(f"start {url}")

        with _forge_reads_at_depth(_issue(16, _GO), _added_by(COLLEAGUE)) as depths:
            [outcome] = self._call(self._register(task), [url])

        assert outcome["status"] == StartStatus.STARTED, outcome
        assert depths
        assert set(depths) == {0}

    def test_an_approved_ticket_with_no_task_gets_its_planning_from_the_door(self) -> None:
        url = _ISSUE.format(9)
        ticket = Ticket.objects.create(
            issue_url=url, overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED
        )
        ticket.merge_extra(set_keys={"start_approval": {"by": "operator:someone", "source": "terminal", "at": "x"}})

        outcome = self._start(url, _issue(9))

        assert outcome["status"] == StartStatus.STARTED, outcome
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1
