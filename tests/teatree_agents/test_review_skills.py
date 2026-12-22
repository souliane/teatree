"""A reviewing dispatch loads the configured per-PR review skills that cover the review's changed paths."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.agents import review_skills
from teatree.agents.prompt import build_system_context
from teatree.agents.review_skills import (
    PER_PR_REVIEW_SKILL,
    accepted_per_pr_review_skills,
    configured_review_skill,
    configured_review_skill_alternates,
    review_skill_scope,
)
from teatree.agents.runner_skill_staging import staged_skills_or_refusal
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import CHANGED_PATHS_UNAVAILABLE, LiveHeadRead
from teatree.core.models import ConfigSetting, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.review.review_skill_diff import ReviewScopeError
from teatree.skill_support.loading import SkillLoadingPolicy
from tests._mutant_table_kit import feature_branch

_CHANGED_PATH = "src/main.ts"


@pytest.fixture(autouse=True)
def _installed_review_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, extensions in {"python-review": ".py", "typescript-review": ".ts .tsx"}.items():
        manifest = tmp_path / ".agents" / "skills" / name / "SKILL.md"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            f"---\nname: {name}\ndescription: Review {name}.\nmetadata:\n  review-extensions: '{extensions}'\n---\n"
            f"Apply the {name} conventions.\n",
            encoding="utf-8",
        )


@contextmanager
def _configured(skill: str, *alternates: str) -> Generator[None]:
    with (
        patch.object(review_skills, "configured_review_skill", return_value=skill),
        patch.object(review_skills, "configured_review_skill_alternates", return_value=alternates),
    ):
        yield


def _review_task(path: Path, *, phase: str = "reviewing") -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
    session = Session.objects.create(ticket=ticket, agent_id="maker:coding")
    repo = feature_branch(path, {"README.md": "Project\n"}, {_CHANGED_PATH: "export const value = 1;\n"})
    Worktree.objects.create(
        ticket=ticket,
        overlay=ticket.overlay,
        repo_path="sample/project",
        branch="feature",
        extra={"worktree_path": str(repo)},
    )
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


def _bundle(task: Task) -> list[str]:
    staged = staged_skills_or_refusal(task, phase="reviewing", overlay_skill_metadata={})
    assert isinstance(staged, tuple)
    return staged[1]


@pytest.mark.django_db
class TestTheReviewingDispatchLoadsItsReviewSkills:
    def test_the_system_context_carries_the_configured_review_skill(self, tmp_path: Path) -> None:
        task = _review_task(tmp_path / "checkout")
        with _configured("typescript-review"):
            context = build_system_context(
                task, skills=_bundle(task), lifecycle_skill=SkillLoadingPolicy.lifecycle_for_phase("reviewing")
            )

        assert "Apply the typescript-review conventions." in context

    def test_the_skill_covering_the_changed_paths_replaces_a_mismatched_one(self, tmp_path: Path) -> None:
        task = _review_task(tmp_path / "checkout")
        with (
            _configured("python-review", "typescript-review"),
            patch("teatree.agents.skill_bundle.active_overlay_review_skills", return_value=["python-review"]),
        ):
            bundle = _bundle(task)

        assert "typescript-review" in bundle
        assert "python-review" not in bundle

    def test_the_review_workflow_skill_stays_beside_the_language_one(self, tmp_path: Path) -> None:
        task = _review_task(tmp_path / "checkout")
        with (
            _configured("typescript-review"),
            patch("teatree.agents.skill_bundle.active_overlay_pr_review_companion", return_value="t3:review"),
        ):
            bundle = _bundle(task)

        assert {"review", "typescript-review"} <= set(bundle)

    @pytest.mark.parametrize("manifest", [None, "metadata: invalid"])
    def test_an_unreadable_review_skill_scope_refuses_the_dispatch(self, tmp_path: Path, manifest: str | None) -> None:
        if manifest is not None:
            path = tmp_path / ".agents" / "skills" / "broken-review" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nname: broken-review\n{manifest}\n---\n", encoding="utf-8")
        task = _review_task(tmp_path / "checkout")
        with _configured("broken-review"):
            refused = staged_skills_or_refusal(task, phase="reviewing", overlay_skill_metadata={})

        assert isinstance(refused, TaskAttempt)
        assert "broken-review" in refused.error

    @pytest.mark.parametrize(
        ("paths", "message"),
        [([], "no changed paths"), ([CHANGED_PATHS_UNAVAILABLE], "Could not read")],
    )
    def test_an_empty_or_unreadable_pull_request_diff_has_no_scope(self, paths: list[str], message: str) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://github.com/sample/project/pull/42")
        with (
            _configured("typescript-review"),
            patch.object(review_skills, "ticket_repo_is_overlay_own", return_value=True),
            patch("teatree.core.merge.ci_rollup._code_host_for"),
            patch.object(CodeHostQuery, "live_head_read", return_value=LiveHeadRead.of("a" * 40)),
            patch.object(CodeHostQuery, "pr_changed_paths", return_value=paths),
            pytest.raises(ReviewScopeError, match=message),
        ):
            review_skill_scope(ticket)


@pytest.mark.django_db
class TestReviewRouting:
    @pytest.fixture
    def _unset_review_skill_by_default(self) -> None:
        """Exercise the overlay's real configured skills."""

    @pytest.mark.parametrize("primary", ["python-review", "t3:architectural-review"])
    def test_unmatched_and_periodic_reviewers_dispatch_the_general_skill(self, tmp_path: Path, primary: str) -> None:
        task = _review_task(tmp_path / "checkout")
        ConfigSetting.objects.set_value("review_skill", primary, scope=task.ticket.overlay)
        scope = review_skill_scope(task.ticket, task=task)
        assert scope is not None
        assert scope.eligible == {PER_PR_REVIEW_SKILL: {_CHANGED_PATH}}
        bundle = _bundle(task)
        assert "review" in bundle
        assert not {"architectural-review", "t3:architectural-review", "python-review"}.intersection(bundle)

    def test_the_ticket_pull_request_wins_over_the_checkout_and_a_closed_pull_request(self, tmp_path: Path) -> None:
        task = _review_task(tmp_path / "sibling")
        ticket = task.ticket
        ticket.issue_url = "https://github.com/souliane/teatree/pull/42"
        ticket.save(update_fields=["issue_url"])
        PullRequest.objects.create(
            ticket=ticket, url="https://github.com/sample/other/pull/7", state=PullRequest.State.CLOSED
        )
        ConfigSetting.objects.set_value("review_skill", "typescript-review", scope=ticket.overlay)
        ConfigSetting.objects.set_value(
            "review_skill_alternates",
            ["architectural-review", "t3:architectural-review", "python-review"],
            scope=ticket.overlay,
        )

        def changed(query: CodeHostQuery) -> list[str]:
            return ["src/main.py"] if query.ref.pr_id == 42 else [_CHANGED_PATH]

        with (
            patch("teatree.core.merge.ci_rollup._code_host_for"),
            patch.object(CodeHostQuery, "live_head_read", return_value=LiveHeadRead.of("a" * 40)),
            patch.object(CodeHostQuery, "pr_changed_paths", changed),
        ):
            bundle = _bundle(task)
        assert "python-review" in bundle
        assert not {"typescript-review", "architectural-review", "t3:architectural-review"}.intersection(bundle)

    def test_a_routed_through_repo_has_no_overlay_diff_scope(self, tmp_path: Path) -> None:
        task = _review_task(tmp_path / "checkout")
        ConfigSetting.objects.set_value("review_skill", "typescript-review", scope=task.ticket.overlay)
        task.ticket.issue_url = "https://github.com/sample/project/issues/1"
        assert review_skill_scope(task.ticket, task=task) is None


class TestTheConfiguredReviewSkills:
    @pytest.mark.parametrize(
        ("configured", "alternates", "accepted"),
        [
            ("elite-review", ("codex-review",), {"elite-review", "codex-review"}),
            ("", ("codex-review",), set()),
            ("architectural-review", (), {PER_PR_REVIEW_SKILL}),
            ("custom-per-pr-review", (), {"custom-per-pr-review"}),
        ],
    )
    def test_the_accepted_skills(self, configured: str, alternates: tuple[str, ...], accepted: set[str]) -> None:
        with _configured(configured, *alternates):
            assert accepted_per_pr_review_skills() == frozenset(accepted)

    def test_the_settings_are_read_for_the_overlay_stripped_and_deduped(self) -> None:
        overlays: list[str | None] = []

        def _settings(overlay: str | None = None) -> SimpleNamespace:
            overlays.append(overlay)
            return SimpleNamespace(review_skill=" deep-review ", review_skill_alternates=[" alt ", "alt", "  "])

        with patch.object(review_skills, "get_effective_settings", _settings):
            assert configured_review_skill("acme-overlay") == "deep-review"
            assert configured_review_skill_alternates("acme-overlay") == ("alt",)
        assert overlays == ["acme-overlay", "acme-overlay"]

    @pytest.mark.parametrize(("overlay", "expected"), [("acme", "acme"), ("", None)])
    def test_the_scope_reads_the_tickets_own_overlay(self, overlay: str, expected: str | None) -> None:
        seen: list[str | None] = []

        def _accepted(name: str | None = None) -> frozenset[str]:
            seen.append(name)
            return frozenset()

        with patch.object(review_skills, "accepted_per_pr_review_skills", _accepted):
            assert review_skill_scope(Ticket(overlay=overlay)) is None
        assert seen == [expected]
