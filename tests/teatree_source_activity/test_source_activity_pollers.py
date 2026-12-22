import os
import re
import tempfile
from importlib import import_module
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.models import ConfigSetting
from teatree.loops.registry import iter_loops
from teatree.seam_default.followup_jobs import factory_followup_scanners
from teatree.smoke.smoke_trigger import scheduled_scanners
from teatree.source_activity.pollers import (
    FORGE_POLLERS,
    NOT_FORGE,
    SCANNER_TRIGGERS,
    Trigger,
    scanner_type_name,
    unclassified,
)
from tests._overlay_hooks import bind_hooks
from tests.teatree_core.gates._retired_core_registry import core_checkout_with_remote

MIN_FORGE_POLLERS = 15
TOPOLOGY = Path(__file__).resolve().parents[2] / "docs" / "blueprint" / "loop-topology.md"
#: A default-branch job an instance reacts to; the built-in default reacts to none.
_FOLLOWED_JOBS = {"example-group/example-product": frozenset({"deploy"})}


class _Review(MagicMock):
    def loop_merge_guard(self, mr_url: str) -> MergeGuard:
        raise NotImplementedError(mr_url)


def _backend() -> OverlayBackends:
    overlay = MagicMock()
    overlay.config.get_review_broadcast_channels.return_value = [("reviews", "C-REVIEWS")]
    overlay.get_followup_repos.return_value = ["example-group/tooling/billingapi"]
    overlay.get_workspace_repos.return_value = []
    bind_hooks(overlay, _Review())
    return OverlayBackends(
        name="t3-teatree",
        hosts=(MagicMock(spec=CodeHostBackend, forge="gitlab"),),
        messaging=MagicMock(spec=MessagingBackend),
        ready_labels=("ready",),
        overlay=overlay,
        identities=("the-owner",),
    )


def _wired_once() -> dict[str, set[str]]:
    backend = _backend()
    by_loop = {
        loop.name: {
            scanner_type_name(job.scanner)
            for job in loop.build_jobs(
                backends=[backend],
                host=MagicMock(spec=CodeHostBackend),
                messaging=MagicMock(spec=MessagingBackend),
                notion_client=MagicMock(),
                ready_labels=("ready",),
            )
        }
        for loop in iter_loops()
    }
    by_loop.setdefault("followup", set()).update(map(scanner_type_name, factory_followup_scanners(backend)))
    by_loop.setdefault("smoke_short", set()).update(map(scanner_type_name, scheduled_scanners(backend)))
    return by_loop


def wired_scanners_by_loop() -> dict[str, set[str]]:
    """Every scanner each loop can wire, whatever the host has installed.

    Whether the ratchet scanner exists (``FACTORY_SRC_DIR`` names a teatree clone) comes from the machine, so a result
    read once passes where the author's tools are present and fails in CI. A clone is named, so the answer is the same
    everywhere. So are the core checkout's origin, which scopes the issue disposition, and a followed job.
    """
    with tempfile.TemporaryDirectory() as clone:
        (Path(clone) / "pyproject.toml").touch()
        (Path(clone) / ".git").mkdir()
        with (
            patch.dict(os.environ, {"FACTORY_SRC_DIR": clone}),
            core_checkout_with_remote("https://github.com/souliane/teatree.git"),
            patch("teatree.loop.domain_ship_jobs.forge_for_repo_slug", return_value="gitlab"),
            patch("teatree.loop.domain_optional_scanner_jobs.followed_gitlab_jobs", return_value=_FOLLOWED_JOBS),
        ):
            return _wired_once()


def wired_scanner_types() -> set[str]:
    return set().union(*wired_scanners_by_loop().values())


def _poller_table() -> dict[str, set[str]]:
    text = TOPOLOGY.read_text(encoding="utf-8")
    table = text[text.index("**Forge pollers.**") : text.index("**Pollers replay, reactions decide.**")]
    rows = [line.split("|") for line in table.splitlines() if line.startswith("| `")]
    return {row[1].strip().strip("`"): set(re.findall(r"`(\w+)`", row[2])) for row in rows}


class TestEveryWiredScannerIsClassified(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", "projects/factory/subscriptions/gitlab-events")

    def test_no_scanner_a_loop_wires_is_missing_from_the_registry(self) -> None:
        wired = wired_scanner_types()

        assert unclassified(wired) == (), "classify each in teatree/source_activity/pollers.py"

    def test_a_scanner_the_registry_does_not_know_is_named(self) -> None:
        known = [next(iter(FORGE_POLLERS)), next(iter(NOT_FORGE))]

        assert unclassified([*known, "teatree.ops.somewhere.NewForgeScanner"]) == (
            "teatree.ops.somewhere.NewForgeScanner",
        )

    def test_the_registry_sees_enough_forge_pollers_to_be_more_than_a_stub(self) -> None:
        assert len(FORGE_POLLERS) >= MIN_FORGE_POLLERS
        assert set(FORGE_POLLERS.values()) <= set(Trigger) - {Trigger.NOT_FORGE}

    def test_every_scanner_has_one_trigger_kind(self) -> None:
        assert SCANNER_TRIGGERS.keys() == {*FORGE_POLLERS, *NOT_FORGE}
        assert {name for name, kind in SCANNER_TRIGGERS.items() if kind is Trigger.NOT_FORGE} == NOT_FORGE

    def test_no_scanner_is_both_a_forge_poller_and_not_one(self) -> None:
        assert FORGE_POLLERS.keys().isdisjoint(NOT_FORGE)

    def test_every_registered_name_is_a_scanner_class_that_still_exists(self) -> None:
        for name in (*FORGE_POLLERS, *NOT_FORGE):
            module, _, qualname = name.rpartition(".")
            assert hasattr(import_module(module), qualname), name

    def test_every_registered_name_is_wired_by_some_loop(self) -> None:
        stale = sorted({*FORGE_POLLERS, *NOT_FORGE} - wired_scanner_types())

        assert stale == [], "remove a scanner no loop wires from teatree/source_activity/pollers.py"

    def test_the_topology_page_lists_every_forge_poller_with_the_loops_that_wire_it(self) -> None:
        by_loop = wired_scanners_by_loop()
        wired = {
            name.rpartition(".")[2]: {loop for loop, scanners in by_loop.items() if name in scanners}
            for name in FORGE_POLLERS
        }

        assert _poller_table() == wired, "\n".join(f"{name}: {sorted(loops)}" for name, loops in sorted(wired.items()))
