"""Per-loop connector preflight — scope the gate to ONE loop's overlay (LOOP-PR-C).

The fleet-wide ``run_connector_preflight`` probes every overlay; a per-loop tick
must not. ``run_loop_connector_preflight`` narrows the gate to the loop's own
overlay and only fires when the loop is enabled + due, so an unrelated overlay's
outage can never ``SystemExit`` an unrelated loop's tick — while the loop's OWN
down connector still fails loud.
"""

import datetime as dt
import os
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.box_probe.connector_preflight import make_connector_preflight
from teatree.core.connector_keys import Connector
from teatree.core.connector_preflight import connector_finding
from teatree.core.factory.report import ReportKind
from teatree.core.models import KnownIssue, Loop, Worktree
from teatree.core.overlay import OverlayBase, ProvisionStep
from teatree.core.overlays.connectors import ConnectorHooks, ConnectorProbe
from teatree.loops.connector_preflight import run_loop_connector_preflight
from teatree.loops.registry import iter_loops


class _CleanOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []


class _SlackDownOverlayConnectors(ConnectorHooks):
    def connector_preflight(self) -> list[ConnectorProbe]:
        def _probe() -> None:
            msg = "Slack auth.test failed: missing_scope"
            raise RuntimeError(msg)

        return [ConnectorProbe(Connector.MESSENGER, _probe)]


class _SlackDownOverlay(_SlackDownOverlayConnectors, OverlayBase):
    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []


@contextmanager
def _registered(overlays: dict[str, OverlayBase]) -> Generator[None]:
    with (
        patch("teatree.core.connector_preflight.get_all_overlays", return_value=overlays),
        patch("teatree.loops.connector_preflight.get_all_overlays", return_value=overlays),
        patch("teatree.core.overlay_loader.OverlayConfigResolver.all_names", return_value=list(overlays)),
        patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays),
    ):
        yield


def _seed(
    name: str, overlay: str, *, enabled: bool = True, delay_seconds: int = 60, last_run_at: dt.datetime | None = None
) -> None:
    Loop.objects.create(
        name=name,
        script=f"src/teatree/loops/{name}/loop.py",
        delay_seconds=delay_seconds,
        overlay=overlay,
        enabled=enabled,
        last_run_at=last_run_at,
    )


class TestRunLoopConnectorPreflight(TestCase):
    def test_clean_own_overlay_returns_none(self) -> None:
        _seed("probe-alpha", overlay="alpha")
        with _registered({"alpha": _CleanOverlay(), "beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("probe-alpha") is None

    def test_unrelated_down_overlay_does_not_systemexit(self) -> None:
        _seed("probe-alpha", overlay="alpha")
        with _registered({"alpha": _CleanOverlay(), "beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("probe-alpha") is None

    def test_own_down_overlay_systemexits(self) -> None:
        _seed("probe-beta", overlay="beta")
        with _registered({"alpha": _CleanOverlay(), "beta": _SlackDownOverlay()}), pytest.raises(SystemExit) as excinfo:
            run_loop_connector_preflight("probe-beta")
        assert excinfo.value.code != 0
        assert "beta" in str(excinfo.value)

    def test_disabled_loop_skips_its_own_down_overlay(self) -> None:
        _seed("probe-beta", overlay="beta", enabled=False)
        with _registered({"beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("probe-beta") is None

    def test_cooling_loop_not_due_skips_its_own_down_overlay(self) -> None:
        _seed("probe-beta", overlay="beta", delay_seconds=3600, last_run_at=timezone.now())
        with _registered({"beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("probe-beta") is None

    def test_missing_loop_row_is_a_noop(self) -> None:
        with _registered({"beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("does-not-exist") is None

    def test_blank_overlay_single_install_preflights_the_one_overlay(self) -> None:
        _seed("probe-beta", overlay="")
        with _registered({"beta": _SlackDownOverlay()}), pytest.raises(SystemExit):
            run_loop_connector_preflight("probe-beta")

    def test_blank_overlay_multi_install_skips_when_ambient_unset(self) -> None:
        _seed("probe-beta", overlay="")
        with (
            _registered({"alpha": _CleanOverlay(), "beta": _SlackDownOverlay()}),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("T3_OVERLAY_NAME", None)
            assert run_loop_connector_preflight("probe-beta") is None

    def test_unknown_overlay_name_skips_rather_than_probing_the_fleet(self) -> None:
        _seed("probe-beta", overlay="ghost")
        with _registered({"alpha": _CleanOverlay(), "beta": _SlackDownOverlay()}):
            assert run_loop_connector_preflight("probe-beta") is None


def _due_on(overlay: str, name: str) -> None:
    due = {"overlay": overlay, "enabled": True, "daily_at": None, "delay_seconds": 60, "last_run_at": None}
    Loop.objects.update_or_create(
        name=name, defaults=due, create_defaults={**due, "script": f"src/teatree/loops/{name}/loop.py"}
    )


class _DownOverlay(OverlayBase):
    """An overlay whose *connector* probe fails with *error*; every other probe passes."""

    def __init__(self, connector: Connector, error: RuntimeError) -> None:
        super().__init__()
        self.down, self.error = connector, error

    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []

    def connector_preflight(self) -> list[ConnectorProbe]:
        def _fails() -> None:
            raise self.error

        return [
            ConnectorProbe(connector, _fails if connector is self.down else lambda: None) for connector in Connector
        ]


class _NoChatOverlay(_CleanOverlay):
    def connector_preflight(self) -> list[ConnectorProbe]:
        return [
            probe if probe.connector is Connector.MESSENGER else ConnectorProbe(probe.connector, lambda: None)
            for probe in make_connector_preflight("beta")
        ]


class TestALoopChecksOnlyTheConnectorsItUses(TestCase):
    def test_with_no_chat_set_up_every_loop_runs_and_no_connector_finding_stays_open(self) -> None:
        connector_finding("beta", Connector.MESSENGER, "an earlier refusal").record()
        with _registered({"beta": _NoChatOverlay()}):
            for mini_loop in iter_loops():
                _due_on("beta", mini_loop.name)
                assert run_loop_connector_preflight(mini_loop.name) is None, mini_loop.name

        assert not KnownIssue.objects.open().filter(kind=ReportKind.ACCESS_REFUSED).exists()

    def test_a_loop_that_uses_the_messenger_still_refuses_naming_the_connector(self) -> None:
        _due_on("beta", "inbox")
        with (
            _registered({"beta": _SlackDownOverlay()}),
            pytest.raises(SystemExit, match=r"Connector preflight failed for overlay 'beta': Slack auth\.test failed"),
        ):
            run_loop_connector_preflight("inbox")

    def test_every_registered_loop_refuses_exactly_when_it_uses_the_connector_that_is_down(self) -> None:
        for down in Connector:
            refused: dict[str, bool] = {}
            with _registered({"beta": _DownOverlay(down, RuntimeError(f"{down} is down"))}):
                for mini_loop in iter_loops():
                    _due_on("beta", mini_loop.name)
                    try:
                        run_loop_connector_preflight(mini_loop.name)
                    except SystemExit:
                        refused[mini_loop.name] = True
                    else:
                        refused[mini_loop.name] = False

            assert refused == {mini_loop.name: down in mini_loop.uses for mini_loop in iter_loops()}, down
            assert any(refused.values()), down

    def test_with_the_forge_down_a_loop_that_reads_no_forge_still_runs(self) -> None:
        with _registered({"beta": _DownOverlay(Connector.FORGE, RuntimeError("the forge is down"))}):
            for name in ("db_backup", "resource_pressure", "snapshot_warmer"):
                _due_on("beta", name)
                assert run_loop_connector_preflight(name) is None
            _due_on("beta", "tickets")
            with pytest.raises(SystemExit, match="the forge is down"):
                run_loop_connector_preflight("tickets")
