"""Repair tickets created by the self-improve ladder use the owning overlay."""

from pathlib import Path
from typing import ClassVar

import pytest

from teatree.core.intake import ticket_start_approval
from teatree.core.models import DeferredQuestion, Ticket
from teatree.loop.self_improve import ActionRung, BudgetVerdict, DetectorReport, Tier, run_action_ladder, run_tier
from teatree.loop.self_improve.schedule import DeliveryRoutes


class _RepairDetector:
    name: ClassVar[str] = "pressure_incident"
    always_on: ClassVar[bool] = False

    def detect(self) -> list[DetectorReport]:
        return [_ticket_report()]


def _ticket_report(state_hash: str = "new") -> DetectorReport:
    return DetectorReport(
        detector="pressure_incident",
        dedup_key="pressure_incident::factory-worker",
        state_hash=state_hash,
        severity="error",
        max_rung=ActionRung.TICKET,
        requested_rung=ActionRung.TICKET,
        summary="Example worker cannot make progress",
    )


class TestSelfImproveOverlayRoute:
    @pytest.mark.django_db
    @pytest.mark.real_start_gate
    def test_a_repair_ticket_queues_planning_on_the_owning_overlay(self) -> None:
        result = run_action_ladder(_ticket_report())

        assert result is not None
        ticket = Ticket.objects.get(pk=result.firing.ticket_id)
        assert not DeferredQuestion.objects.filter(
            dedupe_marker__startswith=f"{ticket_start_approval.MARKER}{ticket.pk}:"
        )
        task = ticket.tasks.get(phase="planning")
        assert ticket.overlay == "t3-teatree"
        assert task.ticket_id == ticket.pk

    @pytest.mark.django_db
    def test_an_unpinned_repair_routes_to_the_only_overlay(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.chdir(tmp_path)

        result = run_action_ladder(_ticket_report())

        assert result is not None
        assert result.rung == ActionRung.TICKET
        assert result.firing.ticket is not None
        assert result.firing.ticket.overlay == "t3-teatree"

    @pytest.mark.django_db
    def test_declared_overlay_routes_repair_when_cwd_has_no_owner(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.chdir(tmp_path)

        result = run_action_ladder(_ticket_report(), overlay_name="t3-teatree")

        assert result is not None
        assert result.firing.ticket is not None
        assert result.firing.ticket.overlay == "t3-teatree"

    @pytest.mark.django_db
    def test_tier_passes_declared_overlay_to_ticket_rung(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.chdir(tmp_path)

        result = run_tier(
            Tier.CHEAP,
            detectors=[_RepairDetector()],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )

        assert len(result.actions) == 1
        assert result.actions[0].firing.ticket is not None
        assert result.actions[0].firing.ticket.overlay == "t3-teatree"
