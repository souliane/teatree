import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from teatree.agents import one_shot
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.start_card_options import Verb
from teatree.core.models import ImplementedIssueMarker, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets import sweep as sweep_module
from teatree.ticket_intake import intake_start_gate as gate
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._source_activity_kit import factory_logins_declared
from tests.teatree_core.intake.test_start_card_answered_in_words import _Model

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_BILLINGAPI = "example-group/tooling/billingapi"
_SLACK = DeferredQuestion.ResolvedVia.SLACK


@pytest.fixture(autouse=True)
def _operators_and_room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    with (
        patch("teatree.core.admission.measured_runtime.recorded_count", return_value=3),
        patch.object(gate, "close_issue_not_planned", return_value=""),
    ):
        yield


def _url(iid: int) -> str:
    return f"https://gitlab.com/{_BILLINGAPI}/-/issues/{iid}"


def _issue(iid: int, *, author: str = _BOT, labels: tuple[str, ...] = ("backend",), **extra: object) -> dict:
    return {
        "web_url": _url(iid),
        "title": f"Export button does nothing {iid}",
        "description": "The export button on the report page does nothing in Safari. Steps are below.",
        "state": "opened",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-02T00:00:00Z",
        "author": {"username": author},
        "labels": list(labels),
        "assignees": [{"username": _BOT}],
        **extra,
    }


def _scan(*issues: dict) -> list[ScanSignal]:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = list(issues)
    scanner = IssueIntakeScanner(
        host=host, overlay_name=FACTORY_OVERLAY, readback_enabled=False, can_claim=True, repo_slugs=(_BILLINGAPI,)
    )
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    config = get_overlay(FACTORY_OVERLAY).config
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        patch.object(config, "factory_instance_name", "vm-box"),
        factory_logins_declared({"gitlab.com": [_BOT]}),
    ):
        return scanner.scan()


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=gate.START_PREFIX).order_by("pk"))


def _answer(card: DeferredQuestion, text: str, via: str = _SLACK) -> None:
    assert card.apply_answer(text, resolved_via=via) is not None


def _labels(card: DeferredQuestion) -> list[str]:
    return [option["label"] for option in json.loads(card.options_json)]


def _card_for(iid: int, *, refined: bool = False) -> DeferredQuestion:
    proposal = gate.Proposal(
        url=_url(iid),
        title=f"Export button does nothing {iid}",
        requester=_BOT,
        summary="The export button on the report page does nothing in Safari.",
        prechecks=("Opened 1 day ago, last activity today, the issue is open.",),
        notes=(),
        stale=False,
        labels=("backend",),
    )
    return gate._record_card(proposal, generation=len(gate._rows_for(_url(iid))), refined=refined)


class TestTheOwnersAnswer:
    def test_start_begins_the_work_the_moment_it_is_applied_without_another_intake_tick(self) -> None:
        _answer(_card_for(1), "start")

        assert gate.apply_answers() == 1

        ticket = Ticket.objects.get(issue_url=_url(1))
        assert ticket.extra["requested_by"] == _BOT
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()
        assert _scan(_issue(1)) == []
        assert len(_cards()) == 1

    def test_start_keeps_the_claim_and_the_budget(self) -> None:
        _answer(_card_for(1), "start")

        with patch.object(get_overlay(FACTORY_OVERLAY), "intake_holds", return_value="3 of 3 slots are held"):
            signals = _scan(_issue(1))

        assert signals == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_start_typed_as_a_word_counts(self) -> None:
        _answer(_card_for(1), "Start.")

        assert len(_scan(_issue(1))) == 1

    def test_a_longer_reply_that_leads_with_start_is_read_by_the_model(self) -> None:
        model = _Model(Verb.NOT_NOW)
        _answer(_card_for(1), "start after the title is rewritten please")

        with patch.object(one_shot, "run_one_shot_strict", side_effect=model):
            assert gate.apply_answers() == 1

        assert len(model.prompts) == 1
        assert not Ticket.objects.filter(issue_url=_url(1)).exists()
        assert len(_cards()) == 1


class TestASkippedIssue:
    def _skip(self, iid: int = 1) -> DeferredQuestion:
        card = _card_for(iid)
        _answer(card, "never")
        assert gate.apply_answers() == 1
        card.refresh_from_db()
        return card

    def test_the_skip_is_kept_for_a_later_list(self) -> None:
        card = self._skip()

        [skipped] = gate.skipped_start_proposals()
        assert (skipped.url, skipped.requester, skipped.question_id) == (_url(1), _BOT, card.pk)
        assert skipped.title.startswith("Export button does nothing")
        assert skipped.skipped_at <= timezone.now()
        assert skipped.prechecks[0].startswith("Opened ")

    def test_the_list_is_newest_first(self) -> None:
        first = self._skip(1)
        second = self._skip(2)

        assert [item.question_id for item in gate.skipped_start_proposals()] == [second.pk, first.pk]

    def test_a_skip_is_applied_once(self) -> None:
        self._skip()

        assert gate.apply_answers() == 0
        assert ImplementedIssueMarker.objects.count() == 1

    @pytest.mark.parametrize(("answer", "closes"), [("never", True), ("on hold", False)])
    def test_a_card_raised_again_without_refine_skips_on_never_and_on_hold_and_only_never_closes(
        self,
        answer: str,
        *,
        closes: bool,
        django_capture_on_commit_callbacks: Callable[..., AbstractContextManager[object]],
    ) -> None:
        card = _card_for(1, refined=True)
        assert _labels(card)[-1] == "on hold"
        _answer(card, answer)

        with (
            patch.object(gate, "close_issue_not_planned", return_value="") as close,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert gate.apply_answers() == 1

        assert close.called is closes
        [skipped] = gate.skipped_start_proposals()
        assert skipped.question_id == card.pk

    def test_the_sweep_applies_the_answers(self) -> None:
        card = _card_for(1)
        _answer(card, "never")

        sweep_module.sweep()

        assert ImplementedIssueMarker.objects.get(issue_url=_url(1)).state == ImplementedIssueMarker.State.DECLINED

    def test_a_dry_sweep_writes_nothing(self) -> None:
        _answer(_card_for(1), "never")

        sweep_module.sweep(dry_run=True)

        assert not ImplementedIssueMarker.objects.exists()

    def test_a_skipped_issue_given_up_before_is_declined_again(self) -> None:
        ImplementedIssueMarker.objects.create(
            issue_url=_url(1), overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.ABANDONED
        )
        card = _card_for(1)
        _answer(card, "never")

        gate.apply_answers()

        assert ImplementedIssueMarker.objects.get(issue_url=_url(1)).state == ImplementedIssueMarker.State.DECLINED


class TestQueueingASkippedIssueAgain:
    def test_an_issue_that_was_not_skipped_is_left_alone(self) -> None:
        _card_for(1)

        assert gate.requeue_skipped_start(_url(1)) is False
        assert gate.requeue_skipped_start(_url(2)) is False


def walk_offered_start_options() -> None:
    labels = _labels(_card_for(20))
    for iid, label in enumerate(labels, start=30):
        card = _card_for(iid)
        _answer(card, label)
        assert gate.apply_answers() == 1
        card.refresh_from_db()
        match Verb(label):
            case Verb.YES:
                assert Task.objects.filter(ticket__issue_url=_url(iid), phase="planning").exists()
            case Verb.NOT_NOW:
                assert gate.NOT_NOW_KEY in card.evidence
            case Verb.NEVER | Verb.ON_HOLD:
                assert any(item.question_id == card.pk for item in gate.skipped_start_proposals())
            case Verb.REFINE:
                assert gate.REFINE_PENDING_KEY in card.evidence
            case _:
                pytest.fail(f"No effect checked for {label!r}")


class TestOfferedStartOptions:
    def test_every_offered_start_option_delivers_its_promised_result(self) -> None:
        walk_offered_start_options()
