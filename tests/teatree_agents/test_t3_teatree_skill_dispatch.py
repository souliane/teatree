"""A t3-teatree dispatch, with the overlay's REAL skill metadata, delivers only real skills."""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.agents._runner_env import DispatchCredential
from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.harness import ClaudeSdkHarness
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.prompt import build_system_context
from teatree.agents.runner_preparation import Preflight, PreparedRun, prepare_run
from teatree.agents.skill_bundle import resolve_skill_bundle
from teatree.config import cold_reader
from teatree.config.cold_reader import SettingRead
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Session, Task, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.skill_support.loading import SkillLoadingPolicy
from tests._core_test_overlay import TeatreeOverlay
from tests._git_repo import make_git_repo, run_git
from tests.factories import planned_ticket
from tests.teatree_core.models._shared import _init_repo_with_branch

_TEATREE_CHECKOUT = Path(__file__).resolve().parents[2]
_DISPATCHED_PHASES = ("coding", "reviewing")
#: The review companion an instance declares; the built-in default declares none.
_REVIEW_COMPANION = "review-bar"


def _install_the_review_companion() -> str:
    """The overlay's review companion ships from a skills repo, not this checkout, so a box installs it."""
    name = get_overlay().config.pr_review_companion
    skill_md = Path.home() / ".claude" / "skills" / name / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text(f"---\nname: {name}\ndescription: The review bar.\n---\n\n# {name}\n", encoding="utf-8")
    return name


class TestT3TeatreeSkillDispatch(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def _task(self, phase: str) -> Task:
        return Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase=phase)

    def _bundle(self, phase: str, worktree: Path) -> list[str]:
        return resolve_skill_bundle(
            phase=phase,
            overlay_skill_metadata=TeatreeOverlay().get_skill_metadata(),
            detection_root=worktree,
            stage_skills=[],
        )

    def _prepare(self, phase: str, worktree: Path, *, task: Task | None = None) -> PreparedRun:
        dispatch = DispatchHarness(
            harness=SimpleNamespace(capabilities=HarnessCapabilities()),
            name="claude_sdk",
            provider=None,
            model=None,
            route_candidate_index=None,
        )
        preflight = Preflight(stage_skills=[], dispatch=dispatch, skills=self._bundle(phase, worktree))
        return prepare_run(
            task or self._task(phase), preflight, phase=phase, handoff=None, credential=DispatchCredential()
        )

    def _dispatch_on_an_ahead_branch(self) -> tuple[Task, Path]:
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _init_repo_with_branch(repo, branch="feature", commits_ahead=1)
        Worktree.objects.create(
            ticket=self.ticket, repo_path=str(repo), branch="feature", extra={"worktree_path": str(repo)}
        )
        task = self._task("coding")
        self._prepare("coding", repo, task=task)
        return task, repo

    def test_a_run_that_lands_no_commit_cannot_claim_the_preexisting_branch_diff(self) -> None:
        task, _ = self._dispatch_on_an_ahead_branch()

        attempt = record_result_envelope(
            task,
            {"summary": "fixed it", "files_modified": [{"path": "f0.txt", "action": "modified"}]},
            usage=AttemptUsage(tool_calls=12, route_candidate_index=0),
        )

        assert attempt.failure_kind == FailureKind.LANDING_UNVERIFIED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_run_that_lands_no_commit_cannot_salvage_the_preexisting_branch_diff(self) -> None:
        task, _ = self._dispatch_on_an_ahead_branch()

        attempt = record_result_envelope(
            task, {"summary": "fixed it"}, usage=AttemptUsage(tool_calls=12), envelope_parsed=False
        )

        assert attempt.error
        assert "files_modified" not in attempt.result

    def test_salvage_names_only_the_files_committed_since_dispatch(self) -> None:
        task, repo = self._dispatch_on_an_ahead_branch()
        (repo / "README.md").write_text("new work\n")
        run_git(repo, "commit", "-am", "update the readme")

        attempt = record_result_envelope(
            task, {"summary": "fixed it"}, usage=AttemptUsage(tool_calls=12), envelope_parsed=False
        )

        assert attempt.error == ""
        assert attempt.result["files_modified"] == [{"path": "README.md", "action": "modified"}]

    def test_a_retry_cannot_claim_a_commit_that_existed_when_it_started(self) -> None:
        task, repo = self._dispatch_on_an_ahead_branch()
        run_git(repo, "commit", "--allow-empty", "-m", "committed before retry")
        self._prepare("coding", repo, task=task)

        attempt = record_result_envelope(
            task,
            {"summary": "fixed it", "files_modified": [{"path": "f0.txt", "action": "modified"}]},
            usage=AttemptUsage(tool_calls=12),
        )

        assert attempt.failure_kind == FailureKind.LANDING_UNVERIFIED

    def test_a_verified_already_fixed_claim_still_lands_on_an_unchanged_branch(self) -> None:
        task, repo = self._dispatch_on_an_ahead_branch()

        attempt = record_result_envelope(
            task,
            {
                "summary": "the branch already holds the fix",
                "fix_record": {
                    "already_fixed": {"verified_head": run_git(repo, "rev-parse", "HEAD"), "evidence": "f0.txt exists"}
                },
            },
            usage=AttemptUsage(tool_calls=12),
        )

        assert attempt.error == ""

    def test_dispatch_requests_no_phantom_skill(self) -> None:
        self.enterContext(patch.object(get_overlay().config, "pr_review_companion", _REVIEW_COMPANION))
        overlay_skill_path = TeatreeOverlay().get_skill_metadata()["skill_path"]
        companion = _install_the_review_companion()
        for phase in _DISPATCHED_PHASES:
            with self.subTest(phase=phase):
                assert overlay_skill_path in self._bundle(phase, _TEATREE_CHECKOUT)
                assurance = self._prepare(phase, _TEATREE_CHECKOUT).skill_assurance

                assert assurance["missing"] == []
                assert (companion in assurance["requested"]) == (phase == "reviewing")
                assert "teatree" not in assurance["requested"]
                assert "skills" not in assurance["requested"]

    def test_the_overlay_skill_path_itself_delivers_internals_outside_a_checkout(self) -> None:
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        assert SkillLoadingPolicy.detect_internals_skill(outside) == []

        assurance = self._prepare("coding", outside).skill_assurance

        assert "internals" in assurance["requested"]
        assert assurance["missing"] == []

    def test_review_embeds_internals_once_when_detector_and_overlay_both_name_it(self) -> None:
        phase = "reviewing"
        context = build_system_context(self._task(phase), skills=self._bundle(phase, _TEATREE_CHECKOUT))

        assert context.count("--- SKILL: internals ---") == 1

    def test_coding_stack_load_block_lists_internals_once(self) -> None:
        prompt = self._prepare("coding", _TEATREE_CHECKOUT).prompt

        assert prompt.splitlines().count("  - /t3:internals") == 1

    def test_coding_dispatch_records_the_round_start_head(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            Worktree.objects.create(
                ticket=self.ticket,
                repo_path=str(repo),
                branch="main",
                extra={"worktree_path": str(repo)},
            )
            self._prepare("coding", repo)
            self.ticket.refresh_from_db(fields=["extra"])
            assert list(self.ticket.extra["brief_start_heads"].values()) == [run_git(repo, "rev-parse", "HEAD")]

    def test_retry_keeps_the_first_round_start_head(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            Worktree.objects.create(
                ticket=self.ticket,
                repo_path=str(repo),
                branch="main",
                extra={"worktree_path": str(repo)},
            )
            task = self._task("coding")
            dispatch = DispatchHarness(
                harness=SimpleNamespace(capabilities=HarnessCapabilities()),
                name="claude_sdk",
                provider=None,
                model=None,
                route_candidate_index=None,
            )
            preflight = Preflight(stage_skills=[], dispatch=dispatch, skills=self._bundle("coding", repo))
            start = run_git(repo, "rev-parse", "HEAD")
            prepare_run(task, preflight, phase="coding", handoff=None, credential=DispatchCredential())
            run_git(repo, "commit", "--allow-empty", "-m", "second")
            prepare_run(task, preflight, phase="coding", handoff=None, credential=DispatchCredential())
            self.ticket.refresh_from_db(fields=["extra"])
            assert self.ticket.extra["brief_start_heads"][str(task.pk)] == start

    def test_claude_child_keeps_native_compaction_available(self) -> None:
        dispatch = DispatchHarness(
            harness=ClaudeSdkHarness(),
            name="claude_sdk",
            provider=None,
            model="claude-opus-5-5",
            route_candidate_index=None,
        )
        prepared = prepare_run(
            self._task("coding"),
            Preflight(stage_skills=[], dispatch=dispatch, skills=[]),
            phase="coding",
            handoff=None,
            credential=DispatchCredential(env={"ANTHROPIC_API_KEY": "key-x"}),
        )

        assert prepared.options.env["DISABLE_COMPACT"] == "0"
        assert prepared.options.env["DISABLE_AUTO_COMPACT"] == "0"
        assert "PreCompact" not in (prepared.options.hooks or {})
        assert prepared.options.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "1000000"

    def test_claude_child_with_an_explicit_window_gets_the_reserve_percentage(self) -> None:
        dispatch = DispatchHarness(
            harness=ClaudeSdkHarness(),
            name="claude_sdk",
            provider=None,
            model="claude-sonnet-4-6",
            route_candidate_index=None,
        )
        original_read = cold_reader.read_setting_confirmed

        def read_window(key: str, **kwargs: object) -> SettingRead:
            if key == "agent_model_context_windows":
                return SettingRead(value={"claude-sonnet-4-6": 200_000}, readable=True)
            return original_read(key, **kwargs)

        with patch("teatree.config.cold_reader.read_setting_confirmed", side_effect=read_window):
            prepared = prepare_run(
                self._task("coding"),
                Preflight(stage_skills=[], dispatch=dispatch, skills=[]),
                phase="coding",
                handoff=None,
                credential=DispatchCredential(
                    env={
                        "ANTHROPIC_API_KEY": "key-x",
                        "DISABLE_COMPACT": "1",
                        "DISABLE_AUTO_COMPACT": "true",
                        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1000000",
                        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "25",
                    }
                ),
            )

        assert prepared.options.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
        assert prepared.options.env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "92.0"
        assert prepared.options.env["DISABLE_COMPACT"] == "0"
        assert prepared.options.env["DISABLE_AUTO_COMPACT"] == "0"

    def test_claude_child_overrides_ambient_compaction_disable_switches(self) -> None:
        dispatch = DispatchHarness(
            harness=ClaudeSdkHarness(),
            name="claude_sdk",
            provider=None,
            model="claude-opus-5-5",
            route_candidate_index=None,
        )
        with patch.dict("os.environ", {"DISABLE_COMPACT": "1", "DISABLE_AUTO_COMPACT": "true"}):
            prepared = prepare_run(
                self._task("coding"),
                Preflight(stage_skills=[], dispatch=dispatch, skills=[]),
                phase="coding",
                handoff=None,
                credential=DispatchCredential(env={"ANTHROPIC_API_KEY": "key-x"}),
            )

        assert prepared.options.env["DISABLE_COMPACT"] == "0"
        assert prepared.options.env["DISABLE_AUTO_COMPACT"] == "0"
