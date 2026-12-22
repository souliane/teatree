"""The triage assessor's findings become owner cards: settled first, then every one asked, then applied.

Driven through the public path: ``TriageAssessorScanner.scan()`` turns PENDING recommendations
into ``DeferredQuestion`` cards and answered cards into ``triage_assessor.answered`` signals, and
the mechanical ``apply_triage_answer`` handler writes the owner's choice to the issue.
"""

from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import IssueCloseReason
from teatree.core.modelkit import gate_registry
from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.models import NEEDS_TRIAGE_LABEL, DeferredQuestion, PendingTriageRecommendation
from teatree.core.send_proxy import OutboundBlockedError
from teatree.loop.mechanical import HANDLERS
from teatree.loop.mechanical_triage import NEEDS_INFO_LABEL
from teatree.loop.scanners.triage_assessor import TriageAssessorScanner
from teatree.loop.scanners.triage_cards import ANSWERED_KIND, CLOSE_IT, LEAVE_IT, MARKER_PREFIX
from teatree.types import RawAPIDict
from tests._card_options import check_offered_choices
from tests._declared_repos import BOT_ACTIONS, declare, entry
from tests.teatree_loop.test_close_dead_issue_mechanical import _Host as _CloseHost
from tests.teatree_loop.test_close_dead_issue_mechanical import _patched

_OVERLAY = "acme"


@pytest.fixture(autouse=True)
def _the_factory_repository_is_swept(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(
        monkeypatch,
        [
            entry("factory", "souliane/teatree", forge="github", actions=list(BOT_ACTIONS)),
            entry("product", "example-org/product", forge="github"),
        ],
        factory_repo="factory",
    )


def _url(number: int) -> str:
    return f"https://github.com/souliane/teatree/issues/{number}"


@dataclass
class _Host(_CloseHost):
    labels: dict[str, list[str]] = field(default_factory=dict)
    added_labels: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def get_issue(self, issue_url: str) -> RawAPIDict:
        issue = super().get_issue(issue_url)
        issue["labels"] = self.labels.get(issue_url, [NEEDS_TRIAGE_LABEL])
        return issue

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        _ = (assignee, repo_slugs)
        return []

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...]) -> list[RawAPIDict]:
        _ = (label, repo_slugs)
        return []

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> RawAPIDict:
        self.added_labels.append((issue_url, add))
        return {}


def _recommend(
    number: int, verdict: str = "close", rationale: str = "The described behaviour no longer exists."
) -> PendingTriageRecommendation:
    row = PendingTriageRecommendation.record_candidate(
        issue_url=_url(number),
        verdict=verdict,
        title=f"Retire the unused widget path {number}",
        rationale=rationale,
        overlay=_OVERLAY,
    )
    assert row is not None
    return row


def _scan(host: _Host) -> list:
    return TriageAssessorScanner(host=host, overlay_name=_OVERLAY, identities=("alice",)).scan()


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER_PREFIX).order_by("pk"))


def _answer(card: DeferredQuestion, text: str) -> None:
    DeferredQuestion.objects.filter(pk=card.pk).update(
        answered_at=timezone.now(), answer_text=text, resolved_via=DeferredQuestion.ResolvedVia.SLACK
    )


class TestEveryFindingBecomesAnOwnerCard(TestCase):
    def test_every_pending_recommendation_gets_its_own_card_with_no_cap(self) -> None:
        rows = [_recommend(number) for number in range(1, 13)]

        _scan(_Host())

        cards = _cards()
        assert len(cards) == len(rows) == 12
        assert all(card.is_pending for card in cards)
        assert all(card.audience == DeferredQuestion.Audience.ADMIN_QUESTION for card in cards)
        assert [row.issue_url in card.evidence.get("quoted", "") for row, card in zip(rows, cards, strict=True)] == [
            True
        ] * 12

    def test_a_second_tick_raises_no_second_card(self) -> None:
        _recommend(1)
        _scan(_Host())
        _scan(_Host())

        assert len(_cards()) == 1


class TestTheFactorySettlesWhatItCan(TestCase):
    def test_a_closed_issue_raises_no_card_and_its_row_records_why(self) -> None:
        row = _recommend(1)

        _scan(_Host(issue_states={row.issue_url: "closed"}))

        row.refresh_from_db()
        assert _cards() == []
        assert row.status == PendingTriageRecommendation.Status.REJECTED
        assert "already closed" in row.action_taken

    def test_an_unreadable_issue_is_asked_about_not_settled(self) -> None:
        _recommend(1)

        _scan(_Host(raise_on_get_issue=True))

        assert len(_cards()) == 1


class TestNothingIsAskedAboutAnIssueOutsideTheSweep(TestCase):
    def test_a_product_issues_recommendation_is_neither_read_nor_carded_and_stays_pending(self) -> None:
        row = PendingTriageRecommendation.record_candidate(
            issue_url="https://github.com/example-org/product/issues/3",
            verdict="close",
            title="Retire the unused export path",
            rationale="The described behaviour no longer exists.",
            overlay=_OVERLAY,
        )
        assert row is not None

        _scan(_Host(raise_on_get_issue=True))

        row.refresh_from_db()
        assert _cards() == []
        assert row.status == PendingTriageRecommendation.Status.PENDING


class TestTheOwnersAnswerIsApplied(TestCase):
    def _answered_signal(self, host: _Host, answer: str) -> tuple[PendingTriageRecommendation, list]:
        row = _recommend(1)
        _scan(host)
        _answer(_cards()[0], answer)
        return row, [signal for signal in _scan(host) if signal.kind == ANSWERED_KIND]

    def test_close_it_closes_the_issue_once_and_approves_the_row(self) -> None:
        host = _Host()
        row, signals = self._answered_signal(host, CLOSE_IT)

        with _patched(host):
            HANDLERS["apply_triage_answer"](signals[0].payload)
            HANDLERS["apply_triage_answer"](signals[0].payload)

        row.refresh_from_db()
        assert host.reasons == [IssueCloseReason.NOT_PLANNED]
        assert row.status == PendingTriageRecommendation.Status.APPROVED
        assert [s for s in _scan(host) if s.kind == ANSWERED_KIND] == []

    def test_a_qualified_close_it_still_closes_the_issue(self) -> None:
        host = _Host()
        row, signals = self._answered_signal(host, qualified_answer(CLOSE_IT, "only after the release"))

        with _patched(host):
            HANDLERS["apply_triage_answer"](signals[0].payload)

        row.refresh_from_db()
        assert host.reasons == [IssueCloseReason.NOT_PLANNED]
        assert row.status == PendingTriageRecommendation.Status.APPROVED

    def test_leave_it_changes_nothing_and_rejects_the_row(self) -> None:
        host = _Host()
        row, signals = self._answered_signal(host, LEAVE_IT)

        with _patched(host):
            HANDLERS["apply_triage_answer"](signals[0].payload)

        row.refresh_from_db()
        assert host.closed == []
        assert row.status == PendingTriageRecommendation.Status.REJECTED

    def test_each_emitted_triage_choice_records_the_promised_issue_outcome(self) -> None:
        for index, verdict in enumerate(("close", "needs_info", "keep"), start=1):
            with self.subTest(verdict=verdict), transaction.atomic():
                self._check_choices(index, verdict)
                transaction.set_rollback(True)

    def _check_choices(self, index: int, verdict: str) -> None:
        row = _recommend(index, verdict=verdict)
        _scan(_Host())
        [card] = _cards()

        def check(label: str) -> None:
            host = _Host()
            _answer(card, label)
            (signal,) = [signal for signal in _scan(host) if signal.kind == ANSWERED_KIND]
            with _patched(host):
                HANDLERS["apply_triage_answer"](signal.payload)

            row.refresh_from_db()
            if label == CLOSE_IT:
                assert host.reasons == [IssueCloseReason.NOT_PLANNED]
                assert row.status == (
                    PendingTriageRecommendation.Status.APPROVED
                    if verdict == "close"
                    else PendingTriageRecommendation.Status.REJECTED
                )
            elif label == "Ask for details":
                assert host.added_labels == [(row.issue_url, (NEEDS_INFO_LABEL,))]
                assert row.status == PendingTriageRecommendation.Status.APPROVED
            elif label in {"Keep it open", LEAVE_IT}:
                assert not host.closed
                assert not host.added_labels
                assert row.status == (
                    PendingTriageRecommendation.Status.APPROVED
                    if label == "Keep it open"
                    else PendingTriageRecommendation.Status.REJECTED
                )
            else:
                pytest.fail(f"No triage outcome for {label}")

        check_offered_choices(card, check)

    def test_a_label_the_forge_write_seam_refuses_is_not_added_and_the_row_stays_pending(self) -> None:
        host = _Host()
        row = _recommend(1, verdict="needs_info")
        _scan(host)
        _answer(_cards()[0], "Ask for details")
        (signal,) = [s for s in _scan(host) if s.kind == ANSWERED_KIND]

        with (
            _patched(host),
            patch("teatree.core.issue_hygiene.route_forge_write", side_effect=OutboundBlockedError("x")),
        ):
            HANDLERS["apply_triage_answer"](signal.payload)

        row.refresh_from_db()
        assert host.added_labels == []
        assert row.status == PendingTriageRecommendation.Status.PENDING

    def test_the_label_goes_out_only_after_the_forge_write_seam_scanned_it(self) -> None:
        host = _Host()
        _recommend(1, verdict="needs_info")
        _scan(host)
        _answer(_cards()[0], "Ask for details")
        (signal,) = [s for s in _scan(host) if s.kind == ANSWERED_KIND]

        with (
            _patched(host),
            patch("teatree.core.issue_hygiene.route_forge_write", side_effect=lambda **kw: kw["text"]) as seam,
        ):
            HANDLERS["apply_triage_answer"](signal.payload)

        assert seam.call_args.kwargs["text"] == NEEDS_INFO_LABEL
        assert len(host.added_labels) == 1


class TestACloseTheDeferralGateRefusesIsSettledAndTold(TestCase):
    def _answered_close(self, host: _Host, rationale: str) -> tuple[PendingTriageRecommendation, dict]:
        row = _recommend(1, rationale=rationale)
        _scan(host)
        _answer(_cards()[0], CLOSE_IT)
        (signal,) = [s for s in _scan(host) if s.kind == ANSWERED_KIND]
        return row, signal.payload

    def test_a_rationale_that_defers_work_settles_the_row_and_tells_the_owner_once(self) -> None:
        host = _Host()
        row, payload = self._answered_close(host, "Superseded; a follow-up redoes it.")

        with (
            _patched(host),
            patch.dict(gate_registry._REGISTRY),
            patch("teatree.loop.mechanical_triage.notify_user") as notify,
        ):
            gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: False)
            HANDLERS["apply_triage_answer"](payload)
            HANDLERS["apply_triage_answer"](payload)

        row.refresh_from_db()
        assert host.closed == []
        assert row.status != PendingTriageRecommendation.Status.PENDING
        assert "Not closed" in row.action_taken
        assert "follow-up" in row.action_taken
        assert [s for s in _scan(host) if s.kind == ANSWERED_KIND] == []
        notify.assert_called_once()
        assert row.issue_url in notify.call_args.args[0]

    def test_a_close_the_forge_write_seam_refuses_stays_pending_and_tells_nobody(self) -> None:
        host = _Host()
        row, payload = self._answered_close(host, "The described behaviour no longer exists.")

        with (
            _patched(host),
            patch("teatree.core.issue_hygiene.route_forge_write", side_effect=OutboundBlockedError("x")),
            patch("teatree.loop.mechanical_triage.notify_user") as notify,
        ):
            HANDLERS["apply_triage_answer"](payload)

        row.refresh_from_db()
        assert row.status == PendingTriageRecommendation.Status.PENDING
        notify.assert_not_called()
