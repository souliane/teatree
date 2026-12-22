"""Worktree-scoped skill/overlay resolution — the dispatch-preflight seam.

A dispatched task runs in its OWN worktree, so ``resolve_skill_bundle`` must
detect framework + overlay skills from the worktree path — or the ticket's repo
clone when no worktree exists yet — never the orchestrator's ambient cwd. These
pin the threading and the fall-back.
"""

import json
import tempfile
from contextlib import ExitStack
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from django.core.management import call_command
from django.test import TestCase

from teatree.agents import skill_bundle
from teatree.agents._runner_options import _resolve_task_cwd
from teatree.agents.phase_agent_skills import declared_skills_for_phase
from teatree.agents.runner_skill_staging import staged_skills_or_refusal
from teatree.agents.skill_bundle import (
    ArchitecturalReviewSkillMissingError,
    resolve_skill_bundle,
    stage_skills_for_dispatch,
)
from teatree.config.settings import OverlayEntry, UserSettings
from teatree.core.models import Task, TaskAttempt, Ticket, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree.clone_paths import dispatch_detection_root
from teatree.skill_support import index as skill_index_mod
from teatree.skill_support.loading import SkillLoadingPolicy
from tests.factories import planned_ticket
from tests.teatree_core.fleet._git_origin import init_with_origin


def _spy_on_cwd(captured: dict[str, Path]) -> object:
    real = SkillLoadingPolicy.select_for_runtime_phase

    def _spy(self: SkillLoadingPolicy, *, cwd: Path, **kwargs: object) -> object:
        captured["cwd"] = cwd
        return real(self, cwd=cwd, **kwargs)

    return _spy


class TestResolveSkillBundleWorktreeScoping(TestCase):
    def test_detects_framework_skill_from_worktree_not_cwd(self) -> None:
        # A worktree that looks like a Django repo resolves ac-django even when
        # the ambient cwd is not a Django repo — the anti-vacuous proof the
        # detection root is the worktree, not Path.cwd(). Path.cwd() is pinned to
        # a marker-free dir so the ambient teatree repo root (which also has
        # manage.py) can't make this pass with the worktree threading reverted.
        with (
            tempfile.TemporaryDirectory() as worktree,
            tempfile.TemporaryDirectory() as ambient,
            patch.object(Path, "cwd", return_value=Path(ambient)),
        ):
            (Path(worktree) / "manage.py").write_text("# django project marker\n")
            bundle = resolve_skill_bundle(
                phase="coding",
                overlay_skill_metadata={},
                detection_root=Path(worktree),
            )
        assert "ac-django" in bundle

    def test_threads_the_detection_root_as_detection_cwd(self) -> None:
        captured: dict[str, Path] = {}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(SkillLoadingPolicy, "select_for_runtime_phase", _spy_on_cwd(captured)),
        ):
            resolve_skill_bundle(phase="coding", overlay_skill_metadata={}, detection_root=Path(tmp))
        assert captured["cwd"] == Path(tmp)

    def test_vanished_root_skips_its_parent_project(self) -> None:
        with tempfile.TemporaryDirectory() as parent, pytest.MonkeyPatch.context() as monkeypatch:
            root = Path(parent)
            monkeypatch.chdir(root)
            (root / "manage.py").touch()
            bundle = resolve_skill_bundle(phase="coding", overlay_skill_metadata={}, detection_root=root / "gone")
        assert "ac-django" not in bundle
        assert "code" in bundle


@pytest.mark.django_db
class TestTicketDispatch:
    def _bundle(self, lane: str, task: Task) -> list[str]:
        if lane == "headless":
            staged = staged_skills_or_refusal(task, phase="coding", overlay_skill_metadata={})
            assert not isinstance(staged, TaskAttempt)
            return staged[1]
        out = StringIO()
        call_command("loop_dispatch", "claim-next", "--json", stdout=out)
        (payload,) = json.loads(out.getvalue())
        assert payload["task_id"] == task.pk
        return list(payload["skill_bundle"])

    @pytest.mark.parametrize("lane", ["headless", "claim-next"])
    @pytest.mark.parametrize("scenario", ["unnamed", "nested-clone", "unreadable-clone-root"])
    def test_phase_and_configured_skills_exclude_stacks_from_other_checkouts(
        self, lane: str, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parent = init_with_origin(tmp_path / "parent", "https://example.com/other/root.git")
        monkeypatch.chdir(parent)
        marker = parent / "src/teatree/__init__.py"
        marker.parent.mkdir(parents=True)
        marker.touch()
        workspace = parent / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
        init_with_origin(workspace / "acme/api", "https://example.com/acme/api.git")
        (parent / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=1"]\n')
        monkeypatch.setattr(get_overlay(), "get_skill_metadata", dict)
        monkeypatch.setitem(get_overlay().config.stage_skills, "coding", ["writing-docs"])
        repos = {"unnamed": [], "nested-clone": ["acme/api"], "unreadable-clone-root": ["acme/missing"]}
        task = planned_ticket(overlay="t3-teatree", repos=repos[scenario]).schedule_coding()

        if scenario == "unreadable-clone-root":
            workspace.chmod(0o300)
        try:
            bundle = self._bundle(lane, task)
        finally:
            workspace.chmod(0o700)

        assert {"code", "architecture-design", "writing-docs"} <= set(bundle)
        assert {"fastapi", "ac-python", "internals"}.isdisjoint(bundle)

    @pytest.mark.parametrize("lane", ["headless", "claim-next"])
    def test_skill_detection_and_execution_select_the_later_matching_worktree(
        self, lane: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(tmp_path / "clones"))
        monkeypatch.setattr(get_overlay(), "get_skill_metadata", dict)
        ticket = planned_ticket(overlay="t3-teatree", repos=["acme/api"])
        wrong = init_with_origin(tmp_path / "wrong", "https://example.com/other/api.git")
        correct = init_with_origin(tmp_path / "current", "https://example.com/acme/api.git")
        (wrong / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=1"]\n')
        (correct / "manage.py").touch()
        Worktree.objects.create(ticket=ticket, repo_path="other/api", extra={"worktree_path": str(wrong)})
        Worktree.objects.create(ticket=ticket, repo_path="acme/api", extra={"worktree_path": str(correct)})
        task = ticket.schedule_coding()

        bundle = self._bundle(lane, task)

        assert "ac-django" in bundle
        assert "fastapi" not in bundle
        assert _resolve_task_cwd(task) == str(correct)


class TestNoWorktreeDetectsFromTheRepoClone(TestCase):
    """The drain process's cwd holds no project file, so a no-worktree dispatch detected nothing."""

    @pytest.fixture(autouse=True)
    def _empty_cwd_and_django_clone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ambient = tmp_path / "drain-cwd"
        self.ambient.mkdir()
        monkeypatch.chdir(self.ambient)
        workspace = tmp_path / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
        self.clone = workspace / "souliane" / "teatree"
        init_with_origin(self.clone, "https://example.com/souliane/teatree.git")
        (self.clone / "pyproject.toml").write_text('[project]\ndependencies = ["django>=6"]\n')

    def test_no_worktree_detects_from_repo_clone_not_cwd(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        captured: dict[str, Path] = {}
        with patch.object(SkillLoadingPolicy, "select_for_runtime_phase", _spy_on_cwd(captured)):
            bundle = resolve_skill_bundle(
                phase="planning",
                overlay_skill_metadata={},
                detection_root=dispatch_detection_root(ticket),
            )
        assert captured["cwd"] == self.clone
        assert captured["cwd"] != Path.cwd()
        assert {"ac-django", "ac-python"} <= set(bundle)


class TestSelfImproveSkillBundle(TestCase):
    @pytest.fixture(autouse=True)
    def _repos(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        workspace = tmp_path / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
        self.product = workspace / "acme" / "api"
        (self.product / ".git").mkdir(parents=True)
        (self.product / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=0.115"]\n')
        self.package = tmp_path / "overlay-package"
        self.package.mkdir()
        (self.package / "manage.py").write_text("# django project\n")

    def test_planning_and_coding_detect_the_package_stack(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})
        entries = [OverlayEntry("other", "", self.package.parent), OverlayEntry("t3-teatree", "", self.package)]
        with (
            patch("teatree.config.discover_overlays", return_value=entries),
            patch("teatree.core.worktree.clone_paths.get_overlay_for_ticket") as overlay,
        ):
            overlay.return_value.get_workspace_repos.return_value = ["acme/api"]
            product_bundle = resolve_skill_bundle(
                phase="planning", overlay_skill_metadata={}, detection_root=self.product
            )
            assert "fastapi" in product_bundle
            root = dispatch_detection_root(ticket)
            for phase in ("planning", "coding"):
                bundle = resolve_skill_bundle(phase=phase, overlay_skill_metadata={}, detection_root=root)
                assert "ac-django" in bundle
                assert "fastapi" not in bundle


class TestResolveSkillBundleStageSkillThreading(TestCase):
    def test_sweep_bundle_keeps_the_previous_skill_set_before_harness_selection(self) -> None:
        bundle = resolve_skill_bundle(phase="backlog_sweep", overlay_skill_metadata={}, stage_skills=[])

        assert "sweeping-tickets" not in bundle

    def test_threaded_stage_skills_bypass_internal_resolution(self) -> None:
        # When the dispatch pre-resolves the overlay stage skills and
        # threads them in, resolve_skill_bundle must not re-resolve them.
        captured: dict[str, object] = {}

        def _spy(self: SkillLoadingPolicy, *, stage_skills: object, **kwargs: object) -> object:
            captured["stage_skills"] = stage_skills
            return SimpleNamespace(skills=[])

        with (
            patch("teatree.agents.skill_bundle.active_overlay_stage_skills") as resolver,
            patch.object(SkillLoadingPolicy, "select_for_runtime_phase", _spy),
        ):
            resolve_skill_bundle(
                phase="coding",
                overlay_skill_metadata={},
                stage_skills=["python-backend"],
            )
        resolver.assert_not_called()
        assert captured["stage_skills"] == ["python-backend"]

    def test_resolves_internally_when_not_threaded(self) -> None:
        with (
            patch("teatree.agents.skill_bundle.active_overlay_stage_skills", return_value=["x"]) as resolver,
            patch.object(SkillLoadingPolicy, "select_for_runtime_phase", return_value=SimpleNamespace(skills=[])),
        ):
            resolve_skill_bundle(phase="coding", overlay_skill_metadata={})
        resolver.assert_called_once_with("coding")


class TestArchitecturalReviewSkillReachesTheBundle(TestCase):
    """``architectural_review`` is scanner-dispatched, so nothing else declares its skill.

    It is in neither ``SUBAGENT_BY_PHASE`` nor the phase->skill map, so
    ``declared_skills_for_phase`` returns nothing and the configured skill reached the
    model as prose in the task description while its body never entered the bundle.
    """

    def _staged(self, name: str) -> list[Path]:
        staged = Path(tempfile.mkdtemp())
        (staged / name).mkdir()
        (staged / name / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
        return [staged]

    def test_the_configured_skill_is_appended_for_the_review_phase(self) -> None:
        with (
            patch.object(skill_bundle, "active_overlay_stage_skills", return_value=["overlay-x"]),
            patch.object(skill_bundle, "_skill_body_dirs", return_value=self._staged("architectural-review")),
        ):
            assert stage_skills_for_dispatch("architectural_review") == ["overlay-x", "architectural-review"]

    def test_every_other_phase_is_untouched(self) -> None:
        with patch.object(skill_bundle, "active_overlay_stage_skills", return_value=["overlay-x"]):
            assert stage_skills_for_dispatch("coding") == ["overlay-x"]

    def test_an_unresolvable_skill_refuses_with_the_name(self) -> None:
        # The embed drops an unresolvable name silently, so dispatching would run the
        # review with no guidance at all — worse than not running it.
        with (
            patch.object(skill_bundle, "active_overlay_stage_skills", return_value=[]),
            patch.object(skill_bundle, "_skill_body_dirs", return_value=self._staged("architectural-review")),
            patch.object(skill_bundle, "ARCHITECTURAL_REVIEW_SKILL", "ac-reviewing-skills"),
            pytest.raises(ArchitecturalReviewSkillMissingError, match="ac-reviewing-skills"),
        ):
            stage_skills_for_dispatch("architectural_review")


def _frontmatter_requires(skill_md: Path) -> list[str]:
    _, frontmatter, _ = skill_md.read_text(encoding="utf-8").split("---", 2)
    return list(yaml.safe_load(frontmatter).get("requires") or [])


def _closure_oracle(names: list[str], roots: list[Path]) -> set[str]:
    """An independent walk of the on-disk ``requires:`` graph — the bundle must equal it."""
    seen: set[str] = set()
    pending = list(names)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        found = next((root / name / "SKILL.md" for root in roots if (root / name / "SKILL.md").is_file()), None)
        if found is not None:
            pending.extend(_frontmatter_requires(found))
    return seen


def _install(name: str, body: str) -> Path:
    path = Path.home() / ".agents" / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\n---\n{body}\n", encoding="utf-8")
    return path


def _no_overlay_skills() -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch.object(skill_bundle, "active_overlay_stage_skills", return_value=[]))
    stack.enter_context(patch.object(skill_bundle, "active_overlay_companion_skills", return_value=[]))
    stack.enter_context(patch.object(skill_bundle, "active_overlay_review_skills", return_value=[]))
    stack.enter_context(patch.object(skill_bundle, "active_overlay_pr_review_companion", return_value=""))
    stack.enter_context(patch("teatree.config.get_effective_settings", return_value=UserSettings()))
    return stack


#: ``find_project_root`` redirects a worktree to its main clone; a test of this tree's skills pins them here.
_THIS_CHECKOUT_SKILLS = Path(__file__).resolve().parents[2] / "skills"


class TestTheRequiresClosureReachesTheDispatchedBundle(TestCase):
    """The headless closure resolved against an EMPTY index, dropping every ``requires``."""

    def _bundle(self, phase: str, worktree: str) -> list[str]:
        with _no_overlay_skills():
            return resolve_skill_bundle(
                phase=phase,
                overlay_skill_metadata={},
                detection_root=Path(worktree),
                stage_skills=stage_skills_for_dispatch(phase),
            )

    def test_the_review_run_bundle_carries_the_generic_review_companion(self) -> None:
        _install("ac-reviewing-codebase", "# generic codebase review method")
        with (
            tempfile.TemporaryDirectory() as worktree,
            patch.object(skill_index_mod, "DEFAULT_SKILLS_DIR", _THIS_CHECKOUT_SKILLS),
        ):
            bundle = self._bundle("architectural_review", worktree)
        assert "ac-reviewing-codebase" in bundle
        assert bundle.index("ac-reviewing-codebase") < bundle.index("architectural-review")

    def test_without_the_requires_line_the_companion_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as local, tempfile.TemporaryDirectory() as worktree:
            skill = Path(local) / "architectural-review" / "SKILL.md"
            skill.parent.mkdir()
            skill.write_text("---\nname: architectural-review\n---\n", encoding="utf-8")
            _install("ac-reviewing-codebase", "# generic codebase review method")
            with patch.object(skill_index_mod, "DEFAULT_SKILLS_DIR", Path(local)):
                bundle = self._bundle("architectural_review", worktree)
        assert bundle == ["architectural-review"]

    def test_every_headless_phase_bundle_equals_its_on_disk_requires_closure(self) -> None:
        for phase in ("planning", "reviewing", "coding"):
            with (
                self.subTest(phase=phase),
                tempfile.TemporaryDirectory() as worktree,
                patch.object(skill_index_mod, "DEFAULT_SKILLS_DIR", _THIS_CHECKOUT_SKILLS),
            ):
                roots = skill_index_mod.harness_skills_dirs()
                declared = declared_skills_for_phase(phase)
                assert declared, f"{phase} declares no skills, so the closure check would be vacuous"
                assert set(self._bundle(phase, worktree)) == _closure_oracle(declared, roots)

    def test_the_planning_bundle_does_not_carry_writing_plans(self) -> None:
        with (
            tempfile.TemporaryDirectory() as worktree,
            patch.object(skill_index_mod, "DEFAULT_SKILLS_DIR", _THIS_CHECKOUT_SKILLS),
        ):
            assert "writing-plans" not in self._bundle("planning", worktree)
