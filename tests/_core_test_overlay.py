"""The core suite's test overlay: a real overlay exercising the full overlay API with teatree's own repo and skills."""

import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, override

from teatree.config import clone_root
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.types import ProvisionStep, RunCommand, SkillMetadata
from teatree.utils.django_db import runner_prefix
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_checked

if TYPE_CHECKING:
    from teatree.core.models import Worktree

_SETTINGS_MODULE = "tests._core_test_overlay_settings"
_OWN_REPO_SLUG = "souliane/teatree"


def _is_forge_repo_path(value: str) -> bool:
    """True for a forge repo path — ``owner/repo`` OR a nested ``group/sub/repo``.

    The nested arm is not cosmetic: the whole PR sweep hangs off this filter, and
    requiring exactly two segments would drop every nested GitLab project the operator
    declares, and the sweep would read the public default only. A single-segment entry is a bare directory name from
    workspace discovery, never a slug, and is still dropped.
    """
    segments = value.split("/")
    return len(segments) > 1 and all(segments)


def _repo_root() -> Path:
    """Return the teatree repository root (directory containing pyproject.toml)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "skills").is_dir():
            return parent
    msg = f"Cannot find teatree repo root from {here}"
    raise FileNotFoundError(msg)


def _discover_workspace_repos() -> list[str]:
    """The teatree repo relative to the CLONE root, or nothing when it lives outside it."""
    try:
        return [str(_repo_root().resolve().relative_to(clone_root().resolve()))]
    except ValueError:
        return []


class TeatreeMetadata(MetadataHooks):
    """Metadata for the bundled teatree overlay."""

    @override
    def get_followup_repos(self) -> list[str]:
        return [repo for repo in self.config.workspace_repos if _is_forge_repo_path(repo)]

    @override
    def get_e2e_config(self) -> dict[str, str]:
        # `-n0`: the dash specs share one live_server; `no:randomly`: they seed in order.
        return {
            "runner": "project",
            "test_dir": "e2e/dash",
            "settings_module": "e2e.dash.settings",
            "pytest_args": "-n0 -p no:randomly -p no:cacheprovider",
        }

    @override
    def get_skill_metadata(self) -> SkillMetadata:
        root = _repo_root()
        return {
            "skill_path": "internals",
            "skill_root": str(root / "skills"),
            "remote_patterns": [_OWN_REPO_SLUG],
        }


class TeatreeProvisioning(ProvisioningHooks):
    @override
    def repo_clone_url(self, repo_name: str) -> str:
        """``FACTORY_REPO_URL`` (the name the container entrypoint reads) for teatree's own repo; ``""`` otherwise."""
        if Path(repo_name).name != "teatree":
            return ""
        return os.environ.get("FACTORY_REPO_URL", "")


def _python_env_ready(repo: Path) -> bool:
    python = repo / ".venv" / "bin" / "python"
    try:
        run_checked([str(python), "-c", ""], cwd=repo, timeout=5)
    except (OSError, CommandFailedError, TimeoutExpired):
        return False
    return True


def _sync_dependencies_step(repo: Path, *, frozen: bool = False) -> ProvisionStep:
    """The ``uv sync`` step, shared by provisioning and by the test run's prerequisites.

    ``subprocess_only`` because it is a pure shellout that touches no ORM, so the
    runner time-boxes it on a worker thread — a network stall aborts loud rather
    than hanging the caller silently.
    """

    def sync_deps() -> None:
        venv = repo / ".venv"
        if (venv.is_dir() or venv.is_symlink()) and not _python_env_ready(repo):
            if venv.is_symlink():
                venv.unlink()
            else:
                shutil.rmtree(venv)
        run_checked(["uv", "sync", *(["--frozen"] if frozen else [])], cwd=repo)

    def python_env_ready() -> bool:
        return _python_env_ready(repo)

    return ProvisionStep(
        name="sync-dependencies",
        callable=sync_deps,
        description="Install Python dependencies with uv sync",
        subprocess_only=True,
        produces=frozenset({"python-deps"}),
        post_condition=python_env_ready,
    )


class TeatreeRuntime(RuntimeHooks):
    @override
    def visual_qa_server(self, worktree: "Worktree") -> RunCommand:
        repo = Path(worktree.checkout_path)
        return RunCommand(
            args=[*runner_prefix(repo, already_synced=True), "e2e/dash/serve.py"],
            cwd=repo,
            env={"DJANGO_SETTINGS_MODULE": "e2e.dash.settings"},
        )

    @override
    def test_command(self, worktree: "Worktree") -> list[str]:
        return ["uv", "run", "pytest"]

    @override
    def pre_run_steps(self, worktree: "Worktree", service: str) -> list[ProvisionStep]:
        """Sync a checkout that was never provisioned, before the test runner is spawned.

        ``t3 review checkout`` materialises a bare worktree — no ``uv sync``, no
        ``.venv`` — so a reviewer's test run had no environment except whatever
        the spawn implicitly built, and a checkout where that could not happen
        reported uv's bare ``Failed to spawn: pytest``.
        """
        on_disk = worktree.worktree_path
        if service not in {"tests", "visual_qa"} or not on_disk:
            return []
        repo = Path(on_disk)
        if service == "visual_qa":
            return [_sync_dependencies_step(repo, frozen=True)]
        return [] if _python_env_ready(repo) else [_sync_dependencies_step(repo)]

    @override
    def lint_command(self, worktree: "Worktree") -> list[str]:
        return ["prek", "run", "--all-files"]


class TeatreeReview(ReviewHooks):
    @override
    def repo_project_paths(self) -> dict[str, str]:
        return {"teatree": _OWN_REPO_SLUG}

    @override
    def visual_qa_targets(self, changed_files: list[str]) -> list[str]:
        from teatree.visual_qa import matches_triggers

        teatree_globs = (
            "src/teatree/**/templates/**",
            "src/teatree/**/static/**",
            "src/teatree/core/views/**",
        )
        if not matches_triggers(changed_files, teatree_globs):
            return []
        return [
            "/dash/board/",
            "/dash/board/lifecycle/",
            "/dash/live/",
            "/dash/cycle-time/",
            "/dash/health/",
            "/dash/loops/",
            "/dash/sessions/",
            "/dash/presets/",
            "/dash/settings/",
            "/dash/skills/",
            "/dash/import-export/",
            "/admin/",
            "/admin/login/",
        ]

    @override
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        # Teatree is a developer CLI / agent harness with no customer-facing
        # product surface, so no change ships to a customer display. The
        # mandatory-E2E gate is a no-op for this overlay.
        _ = changed_files
        return False

    @override
    def mandatory_e2e_exempt_repo_slugs(self) -> tuple[str, ...]:
        return (_OWN_REPO_SLUG,)


class TeatreeOverlay(TeatreeMetadata, TeatreeProvisioning, TeatreeRuntime, TeatreeReview, OverlayBase):
    """Overlay for developing teatree itself."""

    config = OverlayConfig(settings_module=_SETTINGS_MODULE, overlay_name="t3-teatree")

    @override
    def get_repos(self) -> list[str]:
        return ["teatree"]

    @override
    def get_checking_sources(self) -> list[str]:
        # Core supplies owner decisions; this overlay adds no checking sources.
        return []

    @override
    def get_workspace_repos(self) -> list[str]:
        if self.config.workspace_repos:
            return list(self.config.workspace_repos)
        discovered = _discover_workspace_repos()
        return discovered or self.get_repos()

    @override
    def get_provision_steps(self, worktree: "Worktree") -> list[ProvisionStep]:
        # ``worktree.repo_path`` is the repo identifier (e.g. ``teatree``),
        # NOT a filesystem path — the on-disk worktree path lives in ``extra['worktree_path']``
        # and is exposed via ``worktree.worktree_path``. Before, this method used
        # ``Path(worktree.repo_path)`` directly, which produced a relative path like
        # ``teatree`` and caused every ``workspace provision`` to fail with
        # ``FileNotFoundError: 'teatree'`` on the ``sync-dependencies`` step.
        on_disk = worktree.worktree_path
        if not on_disk:
            # Worktree row exists but has not been materialised on disk yet —
            # ``WorktreeRowProvisionRunner`` populates ``extra['worktree_path']`` after
            # ``git worktree add`` succeeds. Provisioning steps require a real directory,
            # so return an empty list (no-op) rather than crash with a misleading path.
            return []
        repo = Path(on_disk)

        return [_sync_dependencies_step(repo)]
