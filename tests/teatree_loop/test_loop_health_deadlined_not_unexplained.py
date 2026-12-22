from dataclasses import replace

import pytest

from teatree.loop.self_improve.detectors.loop_health import LoopHealthDetector
from teatree.loops.loop_staleness import Admission, DeadlinedLoop, LoopHealth, StaleLoop


@pytest.fixture
def health() -> LoopHealth:
    return LoopHealth(
        admission=Admission(mode="auto", source="test", admitted=("resource_pressure",), admitted_total=3),
        stale=(
            StaleLoop(name="resource_pressure", cadence_seconds=300, age_seconds=1500, ever_ran=True, suppressed=False),
        ),
        considered=3,
        deadlined=(DeadlinedLoop(name="resource_pressure", kills=2, deadline_seconds=900, backoff_seconds=1800),),
    )


def test_deadlined_loop_status_keeps_stale_cause(health: LoopHealth) -> None:
    rendered = "\n".join(health.lines())
    assert "STALE:" in rendered
    assert "waiting behind 'resource_pressure'" in rendered
    assert "idle by configuration" not in rendered
    assert not health.ok


class TestLoopHealthDeadlinedNotUnexplained:
    @pytest.mark.django_db
    @pytest.mark.parametrize("remaining", [(), ("tickets",)], ids=["incident", "mixed"])
    def test_deadlined_loop_has_one_incident(self, health: LoopHealth, remaining: tuple[str, ...]) -> None:
        health = replace(health, stale=health.stale + tuple(replace(health.stale[0], name=name) for name in remaining))
        reports = LoopHealthDetector(read_health=lambda _now: health).detect()
        loops = {report.dedup_key: report.payload["loops"] for report in reports}
        expected = {"loop_health::loop::deadlined": ("resource_pressure",)}
        if remaining:
            expected["loop_health::loop::unexplained_stale"] = remaining
        assert loops == expected

    @pytest.mark.django_db
    def test_stale_without_deadline_still_reports(self, health: LoopHealth) -> None:
        health = replace(health, deadlined=())
        reports = LoopHealthDetector(read_health=lambda _now: health).detect()
        assert {report.dedup_key: report.payload["loops"] for report in reports} == {
            "loop_health::loop::unexplained_stale": ("resource_pressure",)
        }

    @pytest.mark.django_db
    def test_other_health_categories_survive(self, health: LoopHealth) -> None:
        health = replace(health, considered=1, driverless=("orphan",))
        reports = LoopHealthDetector(read_health=lambda _now: health).detect()
        assert {report.dedup_key for report in reports} == {
            "loop_health::loop::deadlined",
            "loop_health::loop::driverless",
            "loop_health::loop::frozen_fleet",
        }
