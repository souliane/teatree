import importlib
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.agents.model_tiering import resolve_spawn_model
from teatree.agents.skill_bundle import configured_lifecycle_skill, resolve_skill_bundle
from teatree.config.registries import phase_models
from teatree.config.seed_defaults import shipped_seed_table
from teatree.core.backend_factory import OverlayBackends
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.phases import PhaseCost, phase_cost
from teatree.core.models import Loop, Mode, Task
from teatree.generation import GENERATION_ENV
from teatree.loop.scanners.docs_refresh import DocsRefreshScanner
from teatree.loops.docs_refresh import loop as refresh_loop
from teatree.loops.docs_refresh.loop import DOCS_REFRESH_MAX_PAGES, MINI_LOOP, CadenceScanner
from teatree.loops.loop_table import dispatch_loop_table
from teatree.loops.registry import iter_loops
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.paths import GENERATION_MARKER
from teatree.quality.docs_history import HistoryUnknownError, stale_pages
from teatree.quality.docs_map import MAP_PATH
from teatree.skill_support.demands import DOCS_REFRESH_SKILL
from tests._control_store import bound_control_store
from tests._docs_refresh import make_mapped_repository
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core._migration_graph import core_initial_migration


def test_registry_tools_and_weekly_cadence() -> None:
    assert [row for row in iter_loops() if row.name == "docs_refresh"] == [MINI_LOOP]
    assert MINI_LOOP.default_cadence_seconds == 604800
    assert MINI_LOOP.periodic_phases == ("docs_refresh",)
    assert phase_cost("docs_refresh") is PhaseCost.MAINTENANCE
    assert {"read_file", "write_file", "edit_file", "shell"} <= tools_for_phase("docs_refresh")
    assert "dispatch_subtask" not in tools_for_phase("docs_refresh")
    assert DOCS_REFRESH_MAX_PAGES == 5
    assert DOCS_REFRESH_SKILL == "writing-docs"
    assert phase_models()["docs_refresh"] == "cheap"


def test_frozen_seed_and_fresh_modes() -> None:
    migration = importlib.import_module(f"teatree.core.migrations.{core_initial_migration()}")
    frozen = next(row for row in migration._LOOP_ROWS if row["name"] == "docs_refresh")
    assert frozen["delay_seconds"] == 604800
    assert migration._MODE_ROWS[0]["entries"]["docs_refresh"] is False
    modes = shipped_seed_table("modes")
    assert {name for name, row in modes.items() if row["entries"]["docs_refresh"]} == {"present", "afk"}


def test_job_factory_uses_actual_clone_and_only_the_core_overlay_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_git_repo(tmp_path)
    (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    monkeypatch.setenv("FACTORY_SRC_DIR", str(root))
    host = MagicMock()
    other = OverlayBackends(name="unrelated", hosts=(MagicMock(),))
    core = OverlayBackends(name="t3-teatree", hosts=(host,))
    job = MINI_LOOP.build_jobs(backends=[other, core])[0]
    assert job.overlay == ""
    assert isinstance(job.scanner, CadenceScanner)
    assert job.scanner.scanner.root == root
    assert job.scanner.scanner.overlay_name == "t3-teatree"
    assert job.scanner.scanner.host is host
    assert job.scanner.scanner.skill == "writing-docs"
    assert job.scanner.scanner.max_pages == 5
    held = job.scanner.scan()[0]
    assert held.kind == "docs_refresh.held"
    assert "documentation map is absent" in held.summary
    host.list_my_prs.assert_not_called()


def test_job_factory_falls_back_to_installed_clone_without_a_registered_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FACTORY_SRC_DIR", raising=False)
    job = MINI_LOOP.build_jobs()[0]
    assert isinstance(job.scanner, CadenceScanner)
    assert job.scanner.scanner.root == Path(refresh_loop.__file__).resolve().parents[4]
    assert job.scanner.scanner.host is None


def test_job_factory_follows_the_core_owner_overlay_when_the_core_overlay_is_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_git_repo(tmp_path)
    (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    monkeypatch.setenv("FACTORY_SRC_DIR", str(root))
    monkeypatch.setattr("teatree.core.overlays.repo_ownership.core_owner_overlay", lambda: "acme")
    host = MagicMock()
    stale = OverlayBackends(name="t3-teatree", hosts=(MagicMock(),))
    owner = OverlayBackends(name="acme", hosts=(host,))
    job = MINI_LOOP.build_jobs(backends=[stale, owner])[0]
    assert job.scanner.scanner.overlay_name == "acme"
    assert job.scanner.scanner.host is host


def test_a_baked_image_tree_reads_history_from_the_clone_its_generation_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    clone = make_mapped_repository(workspace / "project")
    make_git_repo(workspace / "unrelated")
    generation = run_git(clone, "rev-parse", "HEAD")
    baked = make_git_repo(tmp_path / "baked")
    (baked / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    (baked / GENERATION_MARKER).write_text(f"{generation}\n")
    (baked / "docs").mkdir()
    (baked / MAP_PATH).write_text((clone / MAP_PATH).read_text())
    monkeypatch.setenv("FACTORY_SRC_DIR", str(baked))
    monkeypatch.setenv(GENERATION_ENV, generation)
    monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
    with pytest.raises(HistoryUnknownError):
        stale_pages(baked)

    root = MINI_LOOP.build_jobs()[0].scanner.scanner.root

    assert root == clone
    assert [row.page.path for row in stale_pages(root)][:1] == ["docs/p6.md"]


def test_a_baked_tree_whose_generation_no_clone_holds_keeps_its_own_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baked = make_git_repo(tmp_path / "baked")
    (baked / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    (baked / GENERATION_MARKER).write_text("d" * 40 + "\n")
    monkeypatch.setenv("FACTORY_SRC_DIR", str(baked))
    monkeypatch.setenv(GENERATION_ENV, "d" * 40)
    monkeypatch.setenv("T3_WORKSPACE_DIR", str(tmp_path / "workspace"))

    assert MINI_LOOP.build_jobs()[0].scanner.scanner.root == baked


def test_no_job_is_built_for_a_retired_core_overlay_without_an_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.overlays.repo_ownership.core_owner_overlay", lambda: None)
    assert MINI_LOOP.build_jobs(backends=[OverlayBackends(name="t3-teatree", hosts=(MagicMock(),))]) == []


class TestDocsRefreshConfiguration(TestCase):
    @pytest.fixture(autouse=True)
    def _fixture_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def test_existing_modes_gain_only_an_off_entry(self) -> None:
        Loop.objects.filter(name="docs_refresh").delete()
        Mode.objects.all().delete()
        Mode.objects.create(name="operator", entries=dict.fromkeys(Loop.objects.values_list("name", flat=True), False))
        for mode in Mode.objects.all():
            mode.entries.pop("docs_refresh", None)
            Mode.objects.filter(pk=mode.pk).update(entries=mode.entries)
        seed_default_loops_and_prompts()
        assert Loop.objects.filter(name="docs_refresh").exists()
        assert Mode.objects.exists()
        assert all(row.entries["docs_refresh"] is False for row in Mode.objects.all())

    def test_idle_adapter_emits_only_internal_observation(self) -> None:
        root = make_mapped_repository(self.tmp_path)
        mapping = root / MAP_PATH
        reviewed = run_git(root, "rev-parse", "HEAD")
        mapping.write_text(re.sub(r'reviewed_at = "[^"]+"', f'reviewed_at = "{reviewed}"', mapping.read_text()))
        run_git(root, "add", "--", MAP_PATH)
        run_git(root, "commit", "-m", "Mark every page reviewed")
        run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        signals = CadenceScanner(DocsRefreshScanner(root=root, overlay_name="example", host=None)).scan()
        assert len(signals) == 1
        assert signals[0].kind == "docs_refresh.not_due"

    def test_adapter_preserves_a_real_scanner_hold(self) -> None:
        root = make_mapped_repository(self.tmp_path)
        signals = CadenceScanner(DocsRefreshScanner(root=root, overlay_name="example", host=None)).scan()
        assert len(signals) == 1
        assert signals[0].kind == "docs_refresh.held"
        assert signals[0].payload["reason"] == "forge backend is unavailable"

    def test_cadence_claim_blocks_a_second_batch_even_after_main_moves(self) -> None:
        root = make_mapped_repository(self.tmp_path)
        (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
        self.monkeypatch.setenv("FACTORY_SRC_DIR", str(root))
        host = MagicMock()
        host.current_user.return_value = "fixture"
        host.list_my_prs.return_value = []
        context = {"backends": [OverlayBackends(name="t3-teatree", hosts=(host,))]}
        now = timezone.now()
        Loop.objects.update_or_create(
            name="docs_refresh",
            defaults={
                "script": "src/teatree/loops/docs_refresh/loop.py",
                "enabled": True,
                "delay_seconds": 604800,
                "last_run_at": None,
            },
        )
        first = dispatch_loop_table(context, now=now, only="docs_refresh")[0]
        assert len(first.jobs) == 1
        first.jobs[0].scanner.scan()
        task = Task.objects.get(phase="docs_refresh")
        frozen = task.ticket.extra["docs_refresh_batch"]
        (root / "src/p0.py").write_text("value = 2\n")
        run_git(root, "add", "--", "src/p0.py")
        run_git(root, "commit", "-m", "Advance main while refresh owns its batch")
        run_git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        assert run_git(root, "rev-parse", "origin/main") != frozen["main_sha"]
        second = dispatch_loop_table(context, now=now + timedelta(seconds=1), only="docs_refresh")[0]
        assert second.jobs == ()
        assert second.blocked_reason == "not due yet on its own cadence"
        assert Task.objects.filter(phase="docs_refresh").count() == 1
        task.ticket.refresh_from_db()
        assert task.ticket.extra["docs_refresh_batch"] == frozen


class TestDocsRefreshRouting(TransactionTestCase):
    @pytest.fixture(autouse=True)
    def _fixture_environment(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def test_configured_tier_and_the_loop_skill_are_used(self) -> None:
        bound_control_store(self).set_settings(
            {
                "agent_stage_models": {"docs_refresh": {"model": "balanced"}},
                "agent_tier_models": {"balanced": "configured-model"},
            }
        )
        assert resolve_spawn_model("docs_refresh", skills=[]) == "configured-model"
        assert configured_lifecycle_skill("docs_refresh") == DOCS_REFRESH_SKILL
        skills = resolve_skill_bundle(phase="docs_refresh", overlay_skill_metadata={}, detection_root=self.tmp_path)
        assert DOCS_REFRESH_SKILL in skills
