"""A recent dispatch on a Python/Django repo that ran without the stack skills it calls for shows on the chip."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config.settings import OverlayEntry
from teatree.core.factory import stack_skill_coverage
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.factory.operational_health import collect_signals
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from tests.teatree_core.fleet._git_origin import init_with_origin


class TestStackSkillCoverageSignal(TestCase):
    @pytest.fixture(autouse=True)
    def _clones(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        workspace = tmp_path / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
        self.package = tmp_path / "overlay-package"
        self.package.mkdir()
        (self.package / "manage.py").write_text("# django project\n")
        product = workspace / "acme" / "api"
        init_with_origin(product, "https://example.com/acme/api.git")
        (product / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=0.115"]\n')
        django_clone = workspace / "souliane" / "teatree"
        init_with_origin(django_clone, "https://example.com/souliane/teatree.git")
        (django_clone / "manage.py").write_text("# django project\n", encoding="utf-8")
        self.docs_clone = workspace / "acme" / "docs-site"
        init_with_origin(self.docs_clone, "https://example.com/acme/docs-site.git")

    def _attempt(
        self,
        *,
        repo: str,
        skills_loaded: list[str],
        receipt: dict[str, list[str]] | None = None,
        exit_code: int | None = None,
    ) -> Task:
        ticket = Ticket.objects.create(repos=[repo])
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
        TaskAttempt.objects.create(
            task=task,
            skills_loaded=skills_loaded,
            exit_code=exit_code,
            result={"skill_assurance": receipt} if receipt is not None else {},
        )
        return task

    def _signal(self) -> HealthSignal | None:
        return next((s for s in collect_signals().signals if s.fingerprint == "stack-skills-missing"), None)

    def test_a_django_dispatch_with_no_stack_skill_names_both(self) -> None:
        task = self._attempt(repo="souliane/teatree", skills_loaded=["internals", "architecture-design"])

        signal = self._signal()

        assert signal is not None
        assert signal.kind == "stack_skills_missing"
        assert "ac-django, ac-python" in signal.summary
        assert str(task.pk) in signal.summary

    def test_an_ac_django_only_bundle_names_ac_python(self) -> None:
        self._attempt(repo="souliane/teatree", skills_loaded=["ac-django", "architecture-design"])

        signal = self._signal()

        assert signal is not None
        assert "ac-python" in signal.summary
        assert "ac-django," not in signal.summary

    def test_a_bundle_carrying_both_raises_nothing(self) -> None:
        self._attempt(repo="souliane/teatree", skills_loaded=["ac-django", "ac-python", "architecture-design"])

        assert self._signal() is None

    def test_a_repo_with_no_python_project_raises_nothing(self) -> None:
        (self.docs_clone.parent / "manage.py").touch()
        self._attempt(repo="acme/docs-site", skills_loaded=["architecture-design"])

        assert self._signal() is None

    def test_an_attempt_that_recorded_no_bundle_is_not_judged(self) -> None:
        self._attempt(repo="souliane/teatree", skills_loaded=[])

        assert self._signal() is None

    def test_an_attempt_with_no_bundle_is_judged_from_its_receipt(self) -> None:
        task = self._attempt(repo="souliane/teatree", skills_loaded=[], receipt={"requested": ["rules", "ac-django"]})

        signal = self._signal()

        assert signal is not None
        assert "ac-python" in signal.summary
        assert "ac-django" not in signal.summary
        assert str(task.pk) in signal.summary

    def test_a_dispatch_root_in_another_checkout_does_not_hide_the_gap(self) -> None:
        task = self._attempt(repo="souliane/teatree", skills_loaded=["rules", "code"])
        Worktree.objects.create(
            ticket=task.ticket, repo_path="acme/docs-site", extra={"worktree_path": str(self.docs_clone)}
        )

        signal = self._signal()

        assert signal is not None
        assert "ac-django, ac-python" in signal.summary

    def test_a_stack_skill_the_run_was_told_to_load_and_never_loaded_is_named(self) -> None:
        task = self._attempt(
            repo="souliane/teatree",
            skills_loaded=["rules", "ac-django", "ac-python"],
            receipt={
                "requested": ["rules", "ac-django", "ac-python"],
                "injected": ["rules"],
                "explicit_load": ["ac-django", "ac-python"],
                "observed_loads": ["ac-django"],
            },
            exit_code=0,
        )

        signal = self._signal()

        assert signal is not None
        assert "never loaded ac-python" in signal.summary
        assert "ac-django" not in signal.summary
        assert str(task.pk) in signal.summary

    def test_a_stack_skill_delivered_in_full_or_observed_loading_raises_nothing(self) -> None:
        self._attempt(
            repo="souliane/teatree",
            skills_loaded=["rules", "ac-django", "ac-python"],
            receipt={
                "requested": ["rules", "ac-django", "ac-python"],
                "injected": ["rules", "ac-python"],
                "explicit_load": ["ac-django"],
                "observed_loads": ["ac-django"],
            },
            exit_code=0,
        )

        assert self._signal() is None

    def test_a_run_that_did_not_finish_is_not_judged_on_its_loads(self) -> None:
        receipt = {
            "requested": ["rules", "ac-django", "ac-python"],
            "injected": ["rules"],
            "explicit_load": ["ac-django", "ac-python"],
            "observed_loads": [],
        }
        self._attempt(repo="souliane/teatree", skills_loaded=["rules", "ac-django", "ac-python"], receipt=receipt)
        self._attempt(
            repo="souliane/teatree", skills_loaded=["rules", "ac-django", "ac-python"], receipt=receipt, exit_code=1
        )

        assert self._signal() is None

    def test_a_read_that_raises_names_the_collector_unread(self) -> None:
        self._attempt(repo="souliane/teatree", skills_loaded=["internals"])

        with patch.object(stack_skill_coverage, "dispatch_detection_root", side_effect=OSError("disk gone")):
            collected = collect_signals()

        assert "stack_skill_coverage_signals" in collected.unread
        assert not [s for s in collected.signals if s.fingerprint == "stack-skills-missing"]

    def test_self_improve_gap_is_measured_against_its_package(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
        attempt = TaskAttempt.objects.create(task=task, skills_loaded=["ac-python", "fastapi"])
        entries = [OverlayEntry("t3-teatree", "", self.package)]
        with (
            patch("teatree.config.discover_overlays", return_value=entries),
            patch("teatree.core.worktree.clone_paths.get_overlay_for_ticket") as overlay,
        ):
            overlay.return_value.get_workspace_repos.return_value = ["acme/api"]
            signal = self._signal()
            assert signal is not None
            assert "ac-django" in signal.summary
            attempt.skills_loaded = ["ac-python", "ac-django"]
            attempt.save(update_fields=["skills_loaded"])
            assert self._signal() is None
