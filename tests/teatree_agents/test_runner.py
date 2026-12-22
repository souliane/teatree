import asyncio
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
from claude_agent_sdk import RateLimitEvent
from claude_agent_sdk.types import RateLimitType
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone
from pydantic_ai.models.test import TestModel

import teatree.agents.runner as runner_mod
import teatree.core.worktree.occupancy as occupancy_mod
from teatree.agents._runner_env import system_child_env
from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.runner import (
    LoopWatchdog,
    _drive_with_heartbeat,
    _limit_match,
    _provider_child_env,
    _resolve_dispatch_lane,
    run_agent,
)
from teatree.agents.runner_usage import _safe_float, _safe_int
from teatree.agents.session_lineage import resume_session_id
from teatree.config import AgentHarnessProvider
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.models import (
    ConfigSetting,
    DeferredQuestion,
    HonestyEscalation,
    IssuedSession,
    LeaseLostError,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.worktree.checkout_state import checkout_state
from teatree.credential_config import ENV_OAUTH_ACCOUNT
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.credentials import CredentialError
from teatree.llm.rate_limits import RateLimitProbeError
from tests._control_store import ControlStore, bound_control_store
from tests._distinct_tiers import DISTINCT_TIER_EFFORT, DISTINCT_TIER_MODELS
from tests._git_repo import run_git
from tests._plan_window import spend_the_ambient_login
from tests.factories import planned_ticket
from tests.teatree_agents._sdk_fake import assistant_text as _assistant_text
from tests.teatree_agents._sdk_fake import assistant_tool_use as _assistant_tool_use
from tests.teatree_agents._sdk_fake import cli_api_error as _cli_api_error
from tests.teatree_agents._sdk_fake import fake_sdk as _fake_sdk
from tests.teatree_agents._sdk_fake import rate_limit_event as _rate_limit_event
from tests.teatree_agents._sdk_fake import result_message as _result_message
from tests.teatree_agents._sdk_fake import success_stream as _success_stream
from tests.teatree_core.fleet._git_origin import init_with_origin
from tests.teatree_core.models._shared import _init_repo_with_branch

if TYPE_CHECKING:
    import psycopg2.extensions


class TestRunHeadless(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def test_captures_structured_result(self) -> None:
        result = {
            "summary": "Done",
            "files_modified": [{"path": "src/x.py", "action": "modified"}],
            "tests_passed": 5,
            "tests_failed": 0,
            "skill_application": [{"skill": "code", "evidence": "tests/sensitive-path.py::secret"}],
        }
        with (
            _fake_sdk(_success_stream(result)),
            patch("teatree.agents.runner_outcomes.record_skill_assurance") as record_skill_assurance,
        ):
            session = Session.objects.create(ticket=self.ticket, agent_id="agent-1")
            task = Task.objects.create(ticket=self.ticket, session=session)

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 0
        assert attempt.result["summary"] == "Done"
        assert attempt.result["tests_passed"] == 5
        assert "skill_application" not in attempt.result
        assert attempt.result["skill_assurance"]["evidence"] == [{"skill": "code", "evidence": "provided"}]
        assert "sensitive-path" not in str(attempt.result)
        assert attempt.result["skill_assurance"]["status"] == "unverified"
        assert "code" in attempt.result["skill_assurance"]["requested"]
        assert task.status == Task.Status.COMPLETED
        record_skill_assurance.assert_called_once_with(
            task_id=task.pk,
            ticket_id=self.ticket.pk,
            attempt_id=attempt.pk,
            assurance=attempt.result["skill_assurance"],
        )

    def test_missing_mandatory_skill_refuses_before_open_and_records_the_gap(self) -> None:
        with (
            _fake_sdk(_success_stream({"summary": "should not run"})),
            patch("teatree.agents.skill_assurance.harness_skills_dirs", return_value=[]),
            patch("teatree.agents.runner_outcomes.record_skill_assurance") as record_skill_assurance,
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            task.claim(claimed_by="test-worker")
            started = timezone.now()
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 1
        assert attempt.result["skill_assurance"]["status"] == "missing"
        assert "code" in attempt.result["skill_assurance"]["missing"]
        assert attempt.input_tokens is None
        assert task.status == Task.Status.PENDING
        assert task.claimed_by == ""
        assert started + timedelta(minutes=5) <= task.not_before <= timezone.now() + timedelta(minutes=5)
        assert attempt.error.startswith("limit_parked: skill_roots_empty")
        assert str(Path.home()) in attempt.error
        record_skill_assurance.assert_called_once_with(
            task_id=task.pk,
            ticket_id=self.ticket.pk,
            attempt_id=attempt.pk,
            assurance=attempt.result["skill_assurance"],
        )

    def test_missing_skill_with_a_populated_install_root_still_fails(self) -> None:
        root = Path.home() / ".agents" / "skills"
        (root / "unrelated").mkdir(parents=True)
        (root / "unrelated" / "SKILL.md").write_text("# unrelated\n", encoding="utf-8")
        with (
            _fake_sdk(_success_stream({"summary": "should not run"})),
            patch("teatree.agents.skill_assurance.harness_skills_dirs", return_value=[]),
        ):
            task = Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket))
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.result["skill_assurance"]["status"] == "missing"

    def test_missing_skill_with_an_unreadable_install_root_still_fails(self) -> None:
        root = Mock()
        root.exists.return_value = True
        root.is_dir.return_value = True
        root.iterdir.side_effect = PermissionError("skill root unreadable")
        with (
            _fake_sdk(_success_stream({"summary": "should not run"})),
            patch("teatree.agents.skill_assurance.harness_skills_dirs", return_value=[]),
            patch("teatree.agents.runner_skill_staging.install_roots", return_value=[root]),
        ):
            task = Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket))
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.result["skill_assurance"]["status"] == "missing"

    def test_real_coding_phase_records_full_body_or_explicit_load_per_required_skill(self) -> None:
        clones = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = init_with_origin(clones / "acme/api", "https://example.com/acme/api.git")
        (checkout / "manage.py").touch()
        self.ticket.repos = ["acme/api"]
        self.ticket.save(update_fields=["repos"])
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(clones)}), _fake_sdk(_success_stream(result)):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0
        assurance = attempt.result["skill_assurance"]
        assert assurance["status"] == "unverified"
        assert {"code", "architecture-design", "ac-django"} <= set(assurance["requested"])
        assert set(assurance["requested"]) <= set(assurance["injected"]) | set(assurance["explicit_load"])

    def test_completed_result_stamps_attempt_usage(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        stream = _success_stream(
            result,
            session_id="sess-xyz",
            num_turns=4,
            total_cost_usd=0.5,
            usage={
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_creation_input_tokens": 50,
                "cache_read_input_tokens": 9000,
            },
            model_usage={"claude-opus-4-8[1m]": {"costUSD": 0.5}},
        )
        with _fake_sdk(stream):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        attempt.refresh_from_db()
        assert attempt.exit_code == 0
        assert attempt.agent_session_id == "sess-xyz"
        assert attempt.cost_usd == pytest.approx(0.5)
        assert attempt.input_tokens == 1000
        assert attempt.output_tokens == 200
        assert attempt.cache_write_tokens == 50
        assert attempt.cache_read_tokens == 9000
        assert attempt.model == "claude-opus-4-8[1m]"
        assert attempt.num_turns == 4

    def test_completed_result_stamps_dispatch_provenance(self) -> None:
        # Tier 3: the attempt records the resolved skill bundle and the
        # per-tier reasoning effort the dispatch actually ran at. coding is a
        # frontier phase, so the effort is xhigh (never blank), and the skill
        # bundle threaded through is the one the run resolved.
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with (
            _fake_sdk(_success_stream(result)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=["t3:code", "t3:rules"]),
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        attempt.refresh_from_db()
        assert attempt.reasoning_effort == "xhigh"
        assert attempt.skills_loaded == ["t3:code", "t3:rules"]

    def test_estimates_cost_from_price_table_when_sdk_cost_absent(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        stream = _success_stream(
            result,
            session_id="sess-noc",
            usage={"input_tokens": 1_000_000, "output_tokens": 0},
            model_usage={"claude-sonnet-5-5": {}},
        )
        with _fake_sdk(stream):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        attempt.refresh_from_db()
        assert attempt.exit_code == 0
        # 1M input tokens at the Sonnet $2/MTok input rate.
        assert attempt.cost_usd == pytest.approx(2.0)

    def test_fails_when_binary_not_found(self) -> None:
        with patch.object(runner_mod.shutil, "which", return_value=None):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 1
        assert "not installed" in attempt.error
        assert task.status == Task.Status.FAILED

    def test_summary_fallback_on_no_json_for_phase_without_evidence_requirement(self) -> None:
        with _fake_sdk([_assistant_text("no structured output"), _result_message()]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)

            attempt = run_agent(task, phase="scoping", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 0
        assert "no structured output" in attempt.result["summary"]
        assert task.status == Task.Status.COMPLETED

    def test_no_json_fails_phase_with_evidence_requirement(self) -> None:
        # A phase that carries its OWN evidence requirement is NOT refused early by the
        # no-envelope guard: it is handed to the recorder so `_salvage_coding_result`
        # can still rescue a coder that committed real work but omitted the
        # envelope. Refusing here would strand a landed branch. Past the salvage the
        # recorder names the omitted ENVELOPE — the run emitted no JSON, so
        # "you omitted `files_modified`" would be a false account of what happened.
        # The tool call is what makes this THAT run rather than one that never acted:
        # a toolless stream is refused earlier, and named for that instead.
        turn = [_assistant_tool_use(), _assistant_text("no structured output"), _result_message()]
        with _fake_sdk([*turn, *turn]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 0
        assert attempt.error == NO_ENVELOPE_ERROR
        assert task.status == Task.Status.FAILED

    def test_fails_when_result_violates_schema(self) -> None:
        bad = {"summary": "OK", "rogue_field": True}
        turn = [_assistant_text(json.dumps(bad)), _result_message()]
        with _fake_sdk([*turn, *turn]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert "unexpected keys" in attempt.error
        assert "rogue_field" in attempt.error
        assert task.status == Task.Status.FAILED

    def test_routes_to_interactive_when_needs_user_input(self) -> None:
        result = {
            "summary": "Blocked on design",
            "needs_user_input": True,
            "user_input_reason": "Need design decision",
        }
        with _fake_sdk(_success_stream(result)):
            session = Session.objects.create(ticket=self.ticket, agent_id="agent-1")
            task = Task.objects.create(
                ticket=self.ticket,
                session=session,
            )

            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 0
        assert attempt.result["needs_user_input"] is True
        assert task.status == Task.Status.COMPLETED
        # There is no terminal to ask at, so the STOP parks as a durable question.
        question = DeferredQuestion.objects.get(parked_task=task)
        assert "Need design decision" in question.question

    def test_escalated_attempt_records_the_effort_sent_to_the_harness(self) -> None:
        session_id = "11111111-2222-3333-4444-555555555555"
        result = {"summary": "Tests complete", "tests_run": ["focused"], "tests_passed": 1, "tests_failed": 0}
        with _fake_sdk(_success_stream(result)):
            session = Session.objects.create(ticket=self.ticket, agent_id=session_id)
            task = Task.objects.create(ticket=self.ticket, session=session, phase="testing")
            HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=session_id)
            attempt = run_agent(task, phase="testing", overlay_skill_metadata={})

        assert attempt.reasoning_effort == "xhigh"


class TestNoResultEnvelopeGuard(TestCase):
    """A run that returned NO result envelope must not be recorded as a success.

    Observed live on the ``pydantic_ai`` lane: the model asked for shell commands
    it had no tools for, produced no JSON, and the run still finished COMPLETED
    with the phase attested on the session. ``_record_success``'s
    ``{"summary": agent_text}`` fallback manufactured an envelope the agent never
    emitted, and every ``record_result_envelope`` gate then passed because the
    phase has no ``PHASE_REQUIRED_EVIDENCE`` entry. The fallback is shared by both
    transports, so the guard is too.
    """

    def _task(self, *, phase: str) -> Task:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        return Task.objects.create(ticket=ticket, session=session, phase=phase)

    def test_prose_only_run_on_an_ungated_phase_is_refused(self) -> None:
        task = self._task(phase="debugging")
        prose = [_assistant_text("I would need to run `git log`, but I have no shell."), _result_message()]
        with _fake_sdk([*prose, *prose]):
            attempt = run_agent(task, phase="debugging", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith("no_result_envelope:")
        assert attempt.result["in_session_refusals"] == ["no_result_envelope"]
        # exit_code 0 WITH an error is the envelope-refusal class, not a crash.
        assert attempt.exit_code == 0
        assert attempt.outcome == TaskAttempt.Outcome.REFUSAL
        # The prose is preserved for diagnosis — never as the completion's evidence.
        assert "no shell" in attempt.result["summary"]

    def test_refusal_does_not_attest_the_phase_on_the_session(self) -> None:
        # ``Session.visited_phases`` is the shipping gate's single source of truth,
        # written by ``Task._record_phase_visit`` on completion. A vacuous
        # run must not leave a phase attestation behind.
        task = self._task(phase="e2e")
        with _fake_sdk([_assistant_text("Nothing to report."), _result_message()]):
            run_agent(task, phase="e2e", overlay_skill_metadata={})

        task.refresh_from_db()
        task.session.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "e2e" not in task.session.visited_phases

    def test_repeated_refusals_fingerprint_identically(self) -> None:
        # The repair loop escalates on two consecutive IDENTICAL failures
        # (``TaskAttempt.error_fingerprint`` / ``repair_loop.is_stalled``). The
        # refusal reason is therefore a constant: folding the agent's prose in
        # would make every no-envelope run look like a brand-new failure.
        attempts = []
        for prose in ("First attempt, no envelope.", "Completely different second attempt."):
            task = self._task(phase="debugging")
            with _fake_sdk([_assistant_text(prose), _result_message()]):
                attempts.append(run_agent(task, phase="debugging", overlay_skill_metadata={}))

        assert attempts[0].error_fingerprint == attempts[1].error_fingerprint
        assert attempts[0].error_fingerprint != ""

    def test_pydantic_ai_lane_is_refused_identically(self) -> None:
        # The lane the hole was observed on, driven through a REAL PydanticAiHarness
        # with a TestModel double (no network): the guard is genuinely shared, not
        # a claude-lane special case.
        task = self._task(phase="debugging")
        harness = PydanticAiHarness(model=TestModel(custom_output_text="I cannot run commands here."))
        with (
            patch.object(
                runner_mod,
                "resolve_dispatch_harness",
                return_value=runner_mod.DispatchHarness(harness=harness, name="fake_harness", provider=None),
            ),
        ):
            attempt = run_agent(task, phase="debugging", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith("no_result_envelope:")

    def test_exempt_phase_still_completes_on_prose(self) -> None:
        # ``retro`` is the second PROSE_SUMMARY_ACCEPTED_PHASES member (``scoping``
        # is pinned by TestRunHeadless above) — byte-identical to before the guard.
        task = self._task(phase="retro")
        with _fake_sdk([_assistant_text("Lessons: be terser."), _result_message()]):
            attempt = run_agent(task, phase="retro", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.error == ""
        assert "be terser" in attempt.result["summary"]


class TestNoResultEnvelopeGuardLeavesEvidenceGatedPhasesAlone(TestCase):
    """An evidence-gated phase keeps its own, more specific refusal AND its salvage.

     The guard is deliberately scoped to phases with no ``PHASE_REQUIRED_EVIDENCE``
     entry. A phase that HAS one is already refused downstream by ``check_evidence``
     — naming the missing field — and only after ``_salvage_coding_result`` has had
     its chance to rescue a coder that committed real work but omitted the envelope.
    Refusing earlier would preempt both.
    """

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def test_coding_prose_only_with_a_landed_commit_is_still_salvaged(self) -> None:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        repo_dir = self._tmp_path / f"repo-{ticket.pk}"
        branch = f"feature-{ticket.pk}"
        _init_repo_with_branch(repo_dir, branch=branch, commits_ahead=1)
        Worktree.objects.create(
            ticket=ticket,
            repo_path=str(repo_dir),
            branch=branch,
            extra={"worktree_path": str(repo_dir), "attested_state": checkout_state(repo_dir).digest},
        )

        turn = [
            _assistant_tool_use("Edit"),
            _assistant_text("implemented it, forgot the envelope"),
            _result_message(),
        ]

        def commits_during_the_run() -> Iterator[Any]:
            (repo_dir / "f0.txt").write_text("changed by the run\n")
            run_git(repo_dir, "commit", "-am", "change f0")
            yield from [*turn, *turn]

        with (
            _fake_sdk(commits_during_the_run()),
            patch.object(occupancy_mod, "read_process_table", return_value=ProcessTable(frozenset(), "/proc")),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED, attempt.error
        assert attempt.result["files_modified"] == [{"path": "f0.txt", "action": "modified"}]


class _UnresolvableStageConfig:
    """An overlay config declaring one stage skill with no SKILL.md on disk."""

    def get_stage_skills(self, phase: str) -> list[str]:
        return ["ghost-stage-skill-xyz"]


class TestRunHeadlessStageSkillResolution(TestCase):
    """The overlay stage skills resolve exactly once per dispatch.

    ``run_agent`` builds the bundle plus both prompts; before the fix each of
    those three re-ran ``active_overlay_stage_skills`` — three warning lines and
    three SKILL.md-lookup passes for one misconfigured skill.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def test_stage_skills_resolved_once_per_dispatch(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with (
            _fake_sdk(_success_stream(result)),
            patch("teatree.agents.runner_skill_staging.stage_skills_for_dispatch", return_value=[]) as dispatch_resolve,
            # The bundle + both prompt builders reach this binding only when they
            # re-resolve; a threaded dispatch must leave it untouched.
            patch("teatree.agents.skill_bundle.active_overlay_stage_skills") as reresolve,
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
            run_agent(task, phase="coding", overlay_skill_metadata={})
        assert dispatch_resolve.call_count == 1
        reresolve.assert_not_called()

    def test_unresolvable_stage_skill_warns_once_per_dispatch(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with (
            _fake_sdk(_success_stream(result)),
            patch("teatree.agents.skill_bundle._active_overlay_config", return_value=_UnresolvableStageConfig()),
            self.assertLogs("teatree.agents.skill_bundle", level="WARNING") as logs,
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
            run_agent(task, phase="coding", overlay_skill_metadata={})
        ghost_warnings = [line for line in logs.output if "ghost-stage-skill-xyz" in line]
        assert len(ghost_warnings) == 1


class TestRunHeadlessUsageLimit(TestCase):
    """A usage/weekly-limit result is CLASSIFIED by cause, then parked for auto-resume.

    The cause is what these pin: a weekly window, a session window and an API-credit
    exhaustion must never be laundered into one another. Only api_credit has no timed
    reset, so only it still lands a terminal FAILED.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def test_weekly_limit_error_recorded_as_usage_limit_not_generic(self) -> None:
        # is_error result whose text names a weekly limit must NOT be a silent
        # success and must NOT be a generic crash — it is a clear limit signal.
        limit_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            result="You've hit your weekly limit. It resets on Jun 14.",
        )
        marked = _cli_api_error("You've hit your weekly limit. It resets on Jun 14.")
        with _fake_sdk([_assistant_text("starting"), marked, limit_message]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code != 0
        assert "subscription_weekly" in attempt.error
        assert "weekly limit" in attempt.error
        assert "credit" not in attempt.error.casefold()
        assert task.status == Task.Status.PENDING, "a timed window PARKS for auto-resume"

    def test_usage_limit_phrase_recorded(self) -> None:
        limit_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            result="Claude usage limit reached for this session.",
        )
        with _fake_sdk([_cli_api_error("Claude usage limit reached for this session."), limit_message]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert "subscription_session" in attempt.error
        assert "usage limit" in attempt.error
        assert task.status == Task.Status.PENDING, "a timed window PARKS for auto-resume"

    def test_credit_balance_too_low_is_api_credit_not_subscription(self) -> None:
        # The billed ANTHROPIC_API_KEY at $0 surfaces HTTP 400 "credit balance
        # is too low" — an API-CREDIT exhaustion, NOT a subscription quota. The
        # operator fix is to add credits at console.anthropic.com.
        credit_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            api_error_status=400,
            result="Your credit balance is too low to access the Anthropic API.",
        )
        with _fake_sdk([_assistant_text("starting"), credit_message]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code != 0
        assert "api_credit" in attempt.error
        assert "console.anthropic.com" in attempt.error
        assert "subscription" not in attempt.error.casefold()
        assert "weekly" not in attempt.error.casefold()
        assert task.status == Task.Status.FAILED

    def test_out_of_credits_is_api_credit_not_subscription(self) -> None:
        # "out of credits" is an API-CREDIT signal — it must NOT be laundered into
        # the generic "subscription quota exhausted" message (the original bug).
        credit_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            result="The request failed: you are out of credits.",
        )
        with _fake_sdk(
            [_cli_api_error("The request failed: you are out of credits.", "billing_error"), credit_message]
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert "api_credit" in attempt.error
        assert "console.anthropic.com" in attempt.error
        assert "subscription" not in attempt.error.casefold()
        assert task.status == Task.Status.FAILED

    def test_session_limit_classified_distinctly_from_weekly(self) -> None:
        # The ~5h rolling SESSION limit resets same-day — it must report a session
        # cause, never the weekly one and never a credit one.
        session_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            result="Claude 5-hour limit reached for this session.",
        )
        with _fake_sdk([_cli_api_error("Claude 5-hour limit reached for this session."), session_message]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert "subscription_session" in attempt.error
        assert "weekly" not in attempt.error.casefold()
        assert "credit" not in attempt.error.casefold()
        assert task.status == Task.Status.PENDING, "a timed window PARKS for auto-resume"

    def test_non_error_result_mentioning_limit_is_not_a_limit_failure(self) -> None:
        # A healthy result whose prose merely discusses a usage limit must not
        # be flagged — the classifier keys on ``is_error``.
        result = {
            "summary": "Added handling for the weekly usage limit edge case",
            "files_modified": [{"path": "src/x.py", "action": "modified"}],
        }
        with _fake_sdk(_success_stream(result)):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code == 0
        assert "usage_limit" not in (attempt.error or "")
        assert task.status == Task.Status.COMPLETED

    def test_non_limit_error_result_is_a_failure_not_a_completion(self) -> None:
        # A ``ResultMessage(is_error=True)`` whose text is NOT a usage-limit
        # message is a genuine FAILED run — it must record a failed
        # attempt and leave the task FAILED, never be laundered into a completion
        # that advances the ticket FSM over a failed run.
        error_message = _result_message(
            subtype="error_during_execution",
            is_error=True,
            result="The agent crashed with an unhandled exception.",
        )
        with _fake_sdk([_assistant_text('{"summary": "partial"}'), error_message]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code != 0
        assert task.status == Task.Status.FAILED

    def test_missing_terminal_result_is_a_failure_not_a_completion(self) -> None:
        # No terminal ``ResultMessage`` at all (the stream ended before the CLI
        # emitted one) is also a failed run, not a silent completion.
        with _fake_sdk([_assistant_text('{"summary": "partial"}')]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code != 0
        assert task.status == Task.Status.FAILED


class TestRunHeadlessMaxTokensTruncationAlert(TestCase):
    """A max-tokens truncation is recorded FAILED AND escalated to the owner — never silent.

    A run cut off at the ``max_tokens`` ceiling (the pydantic_ai lane's
    ``error_max_tokens`` terminal) amputates the result envelope. It must still record the
    failed attempt, and it must ALSO DM the owner through the audited egress so the ceiling
    can be raised — the alert names the phase and the ceiling, never the truncated content.
    The alert is scoped to truncation: an ordinary failed run does not fire it.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def _run_with_terminal(self, terminal: Any) -> tuple[TaskAttempt, Task, Any]:
        with (
            _fake_sdk([_assistant_text('{"summary": "partial"}'), terminal]),
            patch("teatree.agents.runner_truncation.notify_user", return_value=True) as notify,
        ):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
        task.refresh_from_db()
        return attempt, task, notify

    def test_truncation_records_failed_and_alerts_the_owner(self) -> None:
        from teatree.agents.pydantic_ai_config import PYDANTIC_AI_MAX_TOKENS
        from teatree.core.modelkit.notify_policy import NotifyAudience

        terminal = _result_message(
            subtype="error_max_tokens", is_error=True, result="response truncated at the max_tokens ceiling"
        )
        attempt, task, notify = self._run_with_terminal(terminal)

        assert attempt.exit_code != 0
        assert task.status == Task.Status.FAILED
        assert notify.call_count == 1
        alert_text = notify.call_args.args[0]
        assert notify.call_args.kwargs["audience"] is NotifyAudience.ADMIN_ESCALATION
        # Names the phase and the ceiling so the owner can raise it; never the truncated body.
        assert "coding" in alert_text
        assert str(PYDANTIC_AI_MAX_TOKENS) in alert_text
        assert "max_tokens" in alert_text
        assert "response truncated at the max_tokens ceiling" not in alert_text

    def test_ordinary_failure_does_not_alert_the_owner(self) -> None:
        terminal = _result_message(
            subtype="error_during_execution", is_error=True, result="The agent crashed with an unhandled exception."
        )
        attempt, task, notify = self._run_with_terminal(terminal)

        assert attempt.exit_code != 0
        assert task.status == Task.Status.FAILED
        notify.assert_not_called()


class TestRunHeadlessTypedRateLimitWindow(TestCase):
    """A rejected ``RateLimitEvent`` classifies the failure from its TYPED window.

    The per-model 7-day windows (``seven_day_opus`` / ``seven_day_sonnet``)
    matched NO phrase signature, so a weekly cap would land as a generic crash.
    With the typed field wired through ``_collect`` they classify WEEKLY — and the
    result text here names NO limit phrase, so the ONLY path to a weekly verdict is
    the typed window (anti-vacuous: the test fails without the typed wiring).
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def _run(self, *windows: RateLimitEvent) -> tuple[TaskAttempt, Task]:
        terminal = _result_message(
            subtype="error_during_execution", is_error=True, result="The run could not complete."
        )
        with _fake_sdk([_assistant_text("working"), *windows, terminal]):
            session = Session.objects.create(ticket=self.ticket, agent_id="agent-typed")
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
        task.refresh_from_db()
        return attempt, task

    def _run_with_window(self, window: RateLimitType) -> TaskAttempt:
        attempt, task = self._run(_rate_limit_event(window))
        assert task.status == Task.Status.PENDING, "a typed window PARKS for auto-resume"
        return attempt

    def test_a_window_cleared_before_an_unrelated_error_fails_the_task_instead_of_parking_it(self) -> None:
        attempt, task = self._run(_rate_limit_event("five_hour"), _rate_limit_event("five_hour", status="allowed"))

        assert task.status == Task.Status.FAILED
        assert "subscription_session" not in attempt.error

    def test_seven_day_opus_window_recorded_as_subscription_weekly(self) -> None:
        attempt = self._run_with_window("seven_day_opus")
        assert "subscription_weekly" in attempt.error
        assert "seven_day_opus" in attempt.error
        assert "credit" not in attempt.error.casefold()

    def test_seven_day_sonnet_window_recorded_as_subscription_weekly(self) -> None:
        attempt = self._run_with_window("seven_day_sonnet")
        assert "subscription_weekly" in attempt.error
        assert "seven_day_sonnet" in attempt.error


class TestRunHeadlessAllAccountsExhausted(TestCase):
    """Multi-account #C2: with EVERY subscription account drained, a dispatch QUIESCES.

    Pre-dispatch the credential selector raises ``AllTokensExhaustedError``; the headless
    runner must PARK the task (auto-resume at the earliest reset) rather than record a
    terminal FAILED that a human is later pinged about.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def _seed_exhausted(self, pass_path: str, *, reset: Any) -> None:
        from teatree.core.models import AnthropicTokenUsage
        from teatree.core.models.anthropic_token_usage import REJECTED_STATUS, TokenHealthReading

        AnthropicTokenUsage.objects.record(
            pass_path,
            TokenHealthReading(
                organization_id="org-1",
                utilization_5h=0.1,
                utilization_7d=1.0,
                status_5h="allowed",
                status_7d=REJECTED_STATUS,
                reset_5h=None,
                reset_7d=reset,
            ),
        )

    def _configure_three_exhausted_accounts(self) -> Any:
        from datetime import timedelta

        from django.utils import timezone

        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", ["acct/1/oauth", "acct/2/oauth", "acct/3/oauth"])
        earliest = timezone.now() + timedelta(hours=1)
        self._seed_exhausted("acct/1/oauth", reset=timezone.now() + timedelta(hours=4))
        self._seed_exhausted("acct/2/oauth", reset=earliest)  # the soonest to free up
        self._seed_exhausted("acct/3/oauth", reset=timezone.now() + timedelta(hours=3))
        return earliest

    def test_all_exhausted_parks_and_auto_resumes_not_failed(self) -> None:
        from teatree.core.models import UsageWindowState

        earliest = self._configure_three_exhausted_accounts()
        with _fake_sdk([]):  # the run parks pre-dispatch; the SDK is never opened
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING, "PARKED for auto-resume, NOT terminal FAILED"
        assert task.not_before == earliest, "parked until the earliest account frees up"
        assert attempt.error.startswith("limit_parked: ")
        window = UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION)
        assert window is not None
        assert window.resets_at == earliest


def test_limit_match_prefers_the_typed_window_over_the_result_text() -> None:
    # The result text names no limit phrase; the rejected typed window is the only
    # signal, so _limit_match classifies WEEKLY from it (the fallback would be None).
    msg = _result_message(is_error=True, result="The run could not complete.")
    info = _rate_limit_event("seven_day_sonnet").rate_limit_info
    match = _limit_match(msg, info)
    assert match is not None
    assert match.cause is LimitCause.SUBSCRIPTION_WEEKLY
    assert match.phrase == "seven_day_sonnet"


def test_limit_match_typed_window_ignored_when_result_is_not_an_error() -> None:
    # The is_error gate still governs: a healthy run is never failed on a stray
    # rejected window event.
    msg = _result_message(is_error=False, result="done")
    info = _rate_limit_event("seven_day_opus").rate_limit_info
    assert _limit_match(msg, info) is None


def test_limit_match_classifies_weekly_distinctly() -> None:
    msg = _result_message(is_error=True, result="You've hit your weekly limit.")
    match = _limit_match(msg, provider_error="rate_limit")
    assert match is not None
    assert match.cause is LimitCause.SUBSCRIPTION_WEEKLY
    assert match.phrase == "weekly limit"


def test_limit_match_classifies_credit_as_api_credit_not_subscription() -> None:
    msg = _result_message(is_error=True, result="Your credit balance is too low.")
    match = _limit_match(msg, provider_error="billing_error")
    assert match is not None
    assert match.cause is LimitCause.API_CREDIT
    assert "console.anthropic.com" in match.remediation
    assert "subscription" not in match.as_reason().casefold()


def test_limit_match_ignores_a_limit_named_only_in_an_unmarked_cli_result() -> None:
    msg = _result_message(is_error=True, result="You've hit your weekly limit.")
    assert _limit_match(msg) is None


def test_limit_match_ignores_non_error_results() -> None:
    msg = _result_message(is_error=False, result="weekly limit discussed in passing")
    assert _limit_match(msg) is None


def test_limit_match_ignores_unrelated_error() -> None:
    msg = _result_message(is_error=True, result="some other failure")
    assert _limit_match(msg) is None


def test_limit_match_handles_missing_message() -> None:
    assert _limit_match(None) is None


# --- Session resume tests ---

FAKE_SESSION_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"


class TestResumeSessionId(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def _continuing(self, parent: Task | None, *, agent_id: str) -> Task:
        session = Session.objects.create(ticket=self.ticket, agent_id=agent_id)
        return Task.objects.create(
            ticket=self.ticket,
            session=session,
            parent_task=parent,
            session_continuation=Task.SessionContinuation.PARENT,
        )

    def test_from_parent_attempt(self) -> None:
        """Parent task's attempt has an agent_session_id — headless should resume it."""
        parent_session = Session.objects.create(ticket=self.ticket, agent_id="interactive-followup")
        parent_task = Task.objects.create(ticket=self.ticket, session=parent_session)
        IssuedSession.objects.create(session_id=FAKE_SESSION_UUID, task=parent_task)
        TaskAttempt.objects.create(task=parent_task, agent_session_id=FAKE_SESSION_UUID)

        child_task = self._continuing(parent_task, agent_id="coding")

        assert resume_session_id(child_task) == FAKE_SESSION_UUID

    def test_from_parent_session_agent_id(self) -> None:
        """Parent task's session.agent_id is a UUID — headless should resume it."""
        parent_session = Session.objects.create(ticket=self.ticket, agent_id=FAKE_SESSION_UUID)
        parent_task = Task.objects.create(ticket=self.ticket, session=parent_session)
        IssuedSession.objects.create(session_id=FAKE_SESSION_UUID, task=parent_task)

        child_task = self._continuing(parent_task, agent_id="review")

        assert resume_session_id(child_task) == FAKE_SESSION_UUID

    def test_returns_empty_without_parent(self) -> None:
        """A continuation whose parent is gone — nothing to resume."""
        assert resume_session_id(self._continuing(None, agent_id="coding")) == ""

    def test_an_untyped_child_does_not_resume_its_parent(self) -> None:
        parent_session = Session.objects.create(ticket=self.ticket, agent_id=FAKE_SESSION_UUID)
        parent_task = Task.objects.create(ticket=self.ticket, session=parent_session)
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")

        child = Task.objects.create(ticket=self.ticket, session=session, parent_task=parent_task)

        assert resume_session_id(child) == ""

    def test_skips_non_uuid_agent_ids(self) -> None:
        """Parent exists but agent_id is not a UUID — don't resume."""
        parent_session = Session.objects.create(ticket=self.ticket, agent_id="not-a-uuid")
        parent_task = Task.objects.create(ticket=self.ticket, session=parent_session)

        child_task = self._continuing(parent_task, agent_id="coding")

        assert resume_session_id(child_task) == ""


class TestBuildOptionsFailLoudGate(TestCase):
    """A headless run must HARD-deny AskUserQuestion (it is attended-only).

    There is no human at the harness in the SDK/headless lane, so the
    structured ``needs_user_input`` return is the only sanctioned ask-path.
    AskUserQuestion is disallowed on the SDK options so the agent cannot
    silently stall on an unrendered question.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def test_askuserquestion_is_disallowed(self) -> None:
        session = Session.objects.create(ticket=self.ticket, agent_id="agent-1")
        task = Task.objects.create(ticket=self.ticket, session=session)
        options = runner_mod._build_options(task, "ctx", phase="coding", skills=[])
        assert "AskUserQuestion" in (options.disallowed_tools or [])


class TestRunHeadlessResumesParentSession(TestCase):
    def test_resume_session_id_passed_to_sdk_options(self) -> None:
        """A child of a session-carrying parent gets ``resume=<id>`` on the SDK options."""
        result = {"summary": "Continued work", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with _fake_sdk(_success_stream(result)) as client_cls:
            ticket = planned_ticket()
            parent_session = Session.objects.create(ticket=ticket, agent_id=FAKE_SESSION_UUID)
            parent_task = Task.objects.create(ticket=ticket, session=parent_session)
            IssuedSession.objects.create(session_id=FAKE_SESSION_UUID, task=parent_task)

            child_session = Session.objects.create(ticket=ticket, agent_id="coding")
            child_task = Task.objects.create(
                ticket=ticket,
                session=child_session,
                parent_task=parent_task,
                session_continuation=Task.SessionContinuation.PARENT,
            )

            run_agent(child_task, phase="coding", overlay_skill_metadata={})

        assert client_cls.last_options is not None
        assert client_cls.last_options.resume == FAKE_SESSION_UUID

    def test_no_parent_session_leaves_resume_unset(self) -> None:
        result = {"summary": "Fresh", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        with _fake_sdk(_success_stream(result)) as client_cls:
            ticket = planned_ticket()
            session = Session.objects.create(ticket=ticket, agent_id="coding")
            task = Task.objects.create(ticket=ticket, session=session)

            run_agent(task, phase="coding", overlay_skill_metadata={})

        assert client_cls.last_options is not None
        assert client_cls.last_options.resume is None


class TestResolveTaskCwd(TestCase):
    def test_worktree_with_real_repo_path_is_returned(self) -> None:
        import tempfile

        from teatree.agents._runner_options import _resolve_task_cwd
        from teatree.core.models.worktree import Worktree

        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session)
        with tempfile.TemporaryDirectory() as repo_dir:
            Worktree.objects.create(ticket=ticket, repo_path=repo_dir)
            assert _resolve_task_cwd(task) == repo_dir

    def test_worktree_with_missing_repo_path_returns_none(self) -> None:
        from teatree.agents._runner_options import _resolve_task_cwd
        from teatree.core.models.worktree import Worktree

        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session)
        Worktree.objects.create(ticket=ticket, repo_path="/nonexistent/repo/path")
        assert _resolve_task_cwd(task) is None

    def test_architectural_review_with_no_worktree_falls_back_to_t3_repo_clone(self) -> None:
        # The architectural-review daemon's synthetic ticket carries no worktree; the
        # dispatch must start the review IN the teatree main clone so it can Read the
        # tree and run git / `t3 tool verify-gates`. This closes the leaked "no
        # accessible checkout of the teatree repo" half of the bug.
        import tempfile

        from teatree.agents._runner_options import _resolve_task_cwd

        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="architectural_review")
        with tempfile.TemporaryDirectory() as clone_dir:
            (Path(clone_dir) / ".git").mkdir()
            with patch.dict(os.environ, {"FACTORY_SRC_DIR": clone_dir}):
                assert _resolve_task_cwd(task) == clone_dir

    def test_architectural_review_falls_back_to_clone_root_scan_without_t3_repo(self) -> None:
        from teatree.agents._runner_options import _resolve_task_cwd

        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="architectural_review")
        with (
            patch.dict(os.environ, {"FACTORY_SRC_DIR": ""}),
            patch("teatree.core.worktree.clone_scan.find_clone_path", return_value=Path("/ws/souliane/teatree")),
        ):
            assert _resolve_task_cwd(task) == "/ws/souliane/teatree"

    def test_triage_and_directive_phases_with_no_worktree_start_in_the_main_clone(self) -> None:
        from teatree.agents._runner_options import _resolve_task_cwd

        with tempfile.TemporaryDirectory() as clone_dir:
            (Path(clone_dir) / ".git").mkdir()
            for phase in ("triage_assessing", "directive_interpreting"):
                ticket = planned_ticket()
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
                with self.subTest(phase=phase), patch.dict(os.environ, {"FACTORY_SRC_DIR": clone_dir}):
                    assert _resolve_task_cwd(task) == clone_dir

    def test_non_dispatch_phase_with_no_worktree_keeps_unset_cwd(self) -> None:
        # Only the scanner-dispatched review phase falls back to the main clone; every
        # other phase keeps the historical ``None`` when it has no ticket worktree.
        from teatree.agents._runner_options import _resolve_task_cwd

        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        with patch.dict(os.environ, {"FACTORY_SRC_DIR": "/does/not/matter"}):
            assert _resolve_task_cwd(task) is None


def test_collect_ignores_messages_that_are_neither_assistant_nor_result() -> None:
    from teatree.agents.runner import _collect

    class _Other:
        pass

    messages = [_Other(), _assistant_text("hi"), _result_message(session_id="s1"), _Other()]

    class _Client:
        async def query(self, _prompt: str) -> None:
            return None

        async def receive_response(self) -> Any:
            for message in messages:
                yield message

    outcome = asyncio.run(_collect(_Client(), "p"))
    assert outcome.agent_text == "hi"
    assert outcome.result_message is not None
    assert outcome.result_message.session_id == "s1"


def test_attempt_usage_for_missing_message_records_nothing_but_says_the_spend_is_unknown() -> None:
    from teatree.agents.attempt_recorder import AttemptUsage
    from teatree.agents.runner_usage import _attempt_usage

    assert _attempt_usage(None) == AttemptUsage(usage_unknown=True)


# --- _safe_int / _safe_float ---


def test_safe_int_converts_string() -> None:
    assert _safe_int("42") == 42
    assert _safe_int("3.7") == 3  # truncates


def test_safe_int_returns_none_for_invalid() -> None:
    assert _safe_int(None) is None
    assert _safe_int("abc") is None


def test_safe_float_converts_string() -> None:
    assert _safe_float("0.042") == pytest.approx(0.042)


def test_safe_float_returns_none_for_invalid() -> None:
    assert _safe_float(None) is None
    assert _safe_float("abc") is None


# --- Stuck-loop watchdog ---


class TestDriveWithHeartbeat(TestCase):
    """The SDK driver renews the lease and honours the watchdog."""

    def setUp(self) -> None:
        self.ticket = planned_ticket()
        self.session = Session.objects.create(ticket=self.ticket)
        self.task = Task.objects.create(ticket=self.ticket, session=self.session)
        # Threaded ORM access under TestCase's wrapping transaction is a
        # harness artifact, not production behaviour — stub the lease renewal.
        self.enterContext(patch.object(self.task, "renew_lease", new=lambda **_kw: None))

    def _options(self) -> Any:
        return runner_mod._build_options(self.task, "ctx", phase="coding", skills=[])

    def test_collects_text_and_terminal_result(self) -> None:
        messages = [_assistant_text("hello"), _result_message(session_id="s1", num_turns=2)]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        with _fake_sdk(messages):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )

        assert outcome.stuck_reason is None
        assert outcome.agent_text == "hello"
        assert outcome.result_message is not None
        assert outcome.result_message.session_id == "s1"

    def test_renews_lease_during_run(self) -> None:
        renew_count = 0

        def counting_renew(**_kwargs: object) -> None:
            nonlocal renew_count
            renew_count += 1

        self.enterContext(patch.object(self.task, "renew_lease", new=counting_renew))
        messages = [_assistant_text("hello"), _result_message()]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        with _fake_sdk(messages, delay=0.05), patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )

        assert outcome.stuck_reason is None
        assert renew_count >= 1

    def test_heartbeat_renews_with_a_starvation_resilient_lease(self) -> None:
        # The heartbeat runs on the SAME starvable event loop, so it must renew to a
        # lease well wider than the heartbeat interval — otherwise a loaded box's
        # missed renewals let the worker's OWN reclaim scanner yank the live task's
        # lease ("re-claimed by another worker"). Pin the renewed lease at >= 15x the
        # heartbeat interval so realistic starvation cannot cause a false lapse.
        seen_lease: list[int] = []

        def capturing_renew(*, lease_seconds: int = 300, **_kwargs: object) -> None:
            seen_lease.append(lease_seconds)

        self.enterContext(patch.object(self.task, "renew_lease", new=capturing_renew))
        messages = [_assistant_text("hello"), _result_message()]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        with _fake_sdk(messages, delay=0.05), patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02):
            asyncio.run(_drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog))

        assert seen_lease, "the heartbeat must renew the lease at least once during the run"
        assert min(seen_lease) == runner_mod._LEASE_SECONDS, (
            "the heartbeat must renew with the starvation-resilient lease constant"
        )
        assert runner_mod._LEASE_SECONDS >= 900, (
            "the renewed lease must be >= ~15 min so realistic event-loop starvation cannot cause a false lapse"
        )

    def test_runtime_ceiling_interrupts_and_reports_stuck(self) -> None:
        # A stream that never terminates within the runtime ceiling is
        # interrupted and reported as a runtime breach.
        messages = [_assistant_text("step") for _ in range(1000)]
        watchdog = LoopWatchdog(max_runtime_seconds=0.2)
        start = time.monotonic()
        with _fake_sdk(messages, delay=0.05), patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )
        elapsed = time.monotonic() - start

        assert elapsed < 10
        assert outcome.stuck_reason is not None
        assert "runtime" in outcome.stuck_reason

    def test_survives_renew_lease_failure(self) -> None:
        def failing_renew(**_kwargs: object) -> None:
            msg = "DB connection lost"
            raise RuntimeError(msg)

        self.enterContext(patch.object(self.task, "renew_lease", new=failing_renew))
        messages = [_assistant_text("ok"), _result_message()]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        with (
            _fake_sdk(messages, delay=0.05),
            patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02),
            patch("teatree.agents.runner_heartbeat.logger") as mock_logger,
        ):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )

        assert outcome.stuck_reason is None
        assert mock_logger.warning.call_count >= 1

    def test_lease_lost_interrupts_the_duplicate_run(self) -> None:
        # A LeaseLostError from renew_lease means another worker re-claimed the
        # task; this run must abort (interrupt + report stuck) rather than keep
        # driving the same unit alongside the new owner (double-spend).
        from teatree.core.models.errors import LeaseLostError

        def lease_lost_renew(**_kwargs: object) -> None:
            msg = f"lease lost for task {self.task.pk}"
            raise LeaseLostError(msg)

        self.enterContext(patch.object(self.task, "renew_lease", new=lease_lost_renew))
        messages = [_assistant_text("step") for _ in range(1000)]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        start = time.monotonic()
        with _fake_sdk(messages, delay=0.05), patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )
        elapsed = time.monotonic() - start

        assert elapsed < 10
        assert outcome.stuck_reason is not None
        assert "lease lost" in outcome.stuck_reason

    def test_an_unreadable_reclaimer_still_aborts_the_duplicate_run(self) -> None:
        # The reclaimer read-back contends with the very writer that took the claim, so a
        # lock error there is the EXPECTED failure. It must not escape past
        # `except LeaseLostError` into the generic handler, which logs and keeps driving —
        # that turns a lost lease into two drivers on one unit.
        def lease_lost_renew(**_kwargs: object) -> None:
            msg = f"lease lost for task {self.task.pk}"
            raise LeaseLostError(msg)

        self.enterContext(patch.object(self.task, "renew_lease", new=lease_lost_renew))
        messages = [_assistant_text("step") for _ in range(1000)]
        watchdog = LoopWatchdog(max_runtime_seconds=3600)
        start = time.monotonic()
        with (
            _fake_sdk(messages, delay=0.05),
            patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02),
            patch.object(Task.objects, "filter", side_effect=OperationalError("deadlock detected")),
        ):
            outcome = asyncio.run(
                _drive_with_heartbeat(self.task, "p", self._options(), ClaudeSdkHarness(), watchdog=watchdog)
            )
        elapsed = time.monotonic() - start

        assert elapsed < 10
        assert outcome.stuck_reason is not None
        assert "lease lost" in outcome.stuck_reason
        assert outcome.lease_lost is True


class TestHeartbeatLeaseRenewalConnectionHygiene(TestCase):
    """The heartbeat's offloaded lease renewal must close its worker thread's handle.

    ``_drive_with_heartbeat`` renews the lease in an ``asyncio.to_thread`` worker,
    which gets its OWN thread-local Django connection. ``close_old_connections``
    only reaps aged or unusable connections, so the renewal has to close its raw
    handle itself, or the PostgreSQL backend stays connected after the thread is gone.

    The lease write itself is stubbed: a worker thread cannot see the rows this
    ``TestCase`` holds in an uncommitted transaction, and the contract under test
    is the connection hygiene, not the write.
    """

    def test_lease_renewal_closes_its_worker_threads_raw_handle(self) -> None:
        raws: list[psycopg2.extensions.connection] = []

        def _touch_the_orm(_self: Task, **_kwargs: object) -> None:
            from django.db import connection

            connection.ensure_connection()
            raws.append(connection.connection)

        task = Task()
        errors: list[BaseException] = []

        def _renew_on_worker() -> None:
            try:
                runner_mod._renew_lease_closing_connection(task)
            except BaseException as exc:  # noqa: BLE001 — surfaced to the parent as an assertion
                errors.append(exc)

        with patch.object(Task, "renew_lease", _touch_the_orm):
            thread = threading.Thread(target=_renew_on_worker)
            thread.start()
            thread.join()

        assert not errors, errors
        assert raws, "the renewal never opened the worker thread's connection"
        assert raws[0].closed


class TestRunHeadlessRecordsStuckLoop(TestCase):
    """run_agent records a stuck_loop TaskAttempt failure when the watchdog fires."""

    def test_records_stuck_loop_failure_with_the_observed_runtime(self) -> None:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        task = Task.objects.create(ticket=ticket, session=session)
        self.enterContext(patch.object(task, "renew_lease", new=lambda **_kw: None))

        messages = [_assistant_text("step") for _ in range(1000)]
        with (
            _fake_sdk(messages, delay=0.05) as sdk,
            patch.object(runner_mod, "WATCHDOG_MAX_RUNTIME_SECONDS", 0.2),
            patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.02),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.exit_code != 0
        assert "stuck_loop" in attempt.error
        assert "runtime ceiling exceeded" in attempt.error
        assert task.status == Task.Status.FAILED
        assert sdk.streamed_messages < len(messages)


# --- SDK options / model tiering ---


class TestBuildOptions(TestCase):
    """``_build_options`` carries the model, permission mode, and resume id."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def setUp(self) -> None:
        bound_control_store(self).set_settings(
            {"agent_tier_models": DISTINCT_TIER_MODELS, "agent_tier_effort": DISTINCT_TIER_EFFORT}
        )

    def _options_for_phase(self, phase: str) -> Any:
        # The tier ids and efforts are seeded distinct per tier; the phase → tier map
        # resolves through the shipped defaults.
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session)
        return runner_mod._build_options(task, "ctx", phase=phase, skills=[])

    def test_retrospecting_runs_on_balanced(self) -> None:
        options = self._options_for_phase("retrospecting")
        assert options.model == DISTINCT_TIER_MODELS["balanced"]

    def test_reviewing_runs_on_frontier(self) -> None:
        options = self._options_for_phase("reviewing")
        assert options.model == DISTINCT_TIER_MODELS["frontier"]

    def test_coding_runs_on_balanced(self) -> None:
        options = self._options_for_phase("coding")
        assert options.model == DISTINCT_TIER_MODELS["balanced"]

    def test_planning_runs_on_frontier(self) -> None:
        options = self._options_for_phase("planning")
        assert options.model == DISTINCT_TIER_MODELS["frontier"]

    def test_requesting_review_runs_on_cheap(self) -> None:
        options = self._options_for_phase("requesting_review")
        assert options.model == DISTINCT_TIER_MODELS["cheap"]

    def test_testing_runs_on_balanced(self) -> None:
        options = self._options_for_phase("testing")
        assert options.model == DISTINCT_TIER_MODELS["balanced"]

    def test_permission_mode_bypasses_prompts(self) -> None:
        options = self._options_for_phase("coding")
        assert options.permission_mode == "bypassPermissions"

    def test_pydantic_lane_can_read_only_the_requested_skill_directory(self) -> None:
        from teatree.agents._runner_options import SpawnOverrides

        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session)
        fixture_root = Path(__file__).parents[1] / "fixtures" / "agent_skills"
        with patch("teatree.agents._runner_options.harness_skills_dirs", return_value=[fixture_root]):
            options = runner_mod._build_options(
                task,
                "ctx",
                phase="coding",
                skills=["ac-django"],
                overrides=SpawnOverrides(harness_name="pydantic_ai"),
            )

        assert str(fixture_root / "ac-django") in options.add_dirs
        assert str(fixture_root / "ac-python") not in options.add_dirs

    def test_frontier_phase_pins_adaptive_thinking_and_the_frontier_effort(self) -> None:
        options = self._options_for_phase("planning")
        assert options.thinking == {"type": "adaptive"}
        assert options.effort == DISTINCT_TIER_EFFORT["frontier"]

    def test_balanced_phase_pins_adaptive_thinking_and_the_balanced_effort(self) -> None:
        options = self._options_for_phase("testing")
        assert options.thinking == {"type": "adaptive"}
        assert options.effort == DISTINCT_TIER_EFFORT["balanced"]

    def test_cheap_phase_pins_the_cheap_tier_effort_explicitly(self) -> None:
        options = self._options_for_phase("requesting_review")
        assert options.effort == DISTINCT_TIER_EFFORT["cheap"]

    def test_system_prompt_appends_claude_code_preset(self) -> None:
        # A plain-str system_prompt REPLACES the claude_code preset (the SDK maps
        # it to --system-prompt); a headless run must APPEND to the preset (the
        # deleted ``claude -p`` path used --append-system-prompt), or every
        # production run loses the Claude Code preset.
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session)
        options = runner_mod._build_options(task, "my context", phase="coding", skills=[])
        assert options.system_prompt == {
            "type": "preset",
            "preset": "claude_code",
            "append": "my context",
            # Prompt caching on this lane is CLI-internal with no ``cache_control``
            # surface, so prefix stability is the only available lever: the preset's
            # per-run sections (cwd, git status) must not sit inside the cached prefix.
            "exclude_dynamic_sections": True,
        }

    def test_honesty_escalation_raises_testing_effort(self) -> None:
        session_id = "11111111-2222-3333-4444-555555555555"
        session = Session.objects.create(ticket=self.ticket, agent_id=session_id)
        task = Task.objects.create(ticket=self.ticket, session=session)
        HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=session_id)
        options = runner_mod._build_options(task, "ctx", phase="testing", skills=[])
        assert options.model == DISTINCT_TIER_MODELS["frontier"]
        assert options.effort == DISTINCT_TIER_EFFORT["frontier"]

    def test_model_and_effort_use_one_honesty_decision(self) -> None:
        session_id = "11111111-2222-3333-4444-555555555555"
        session = Session.objects.create(ticket=self.ticket, agent_id=session_id)
        task = Task.objects.create(ticket=self.ticket, session=session)
        HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=session_id)
        with patch("teatree.agents.model_tiering._honesty_escalation_active", side_effect=[True, False]) as active:
            options = runner_mod._build_options(task, "ctx", phase="testing", skills=[])
        active.assert_called_once()
        assert options.effort == DISTINCT_TIER_EFFORT["frontier"]


class TestBuildOptionsSpawnModelFloor(TestCase):
    """``_build_options`` routes the SDK model through ``resolve_spawn_model``.

    The model is the most-capable-wins floor merge of the per-phase tier and the
    per-skill MODEL floors of the loaded skills. The per-skill floor is MODEL only:
    effort is per-abstract-TIER (via ``resolve_spawn_effort``).
    """

    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = planned_ticket()

    def setUp(self) -> None:
        self.store = bound_control_store(self)

    def _options(self, phase: str, *, skills: list[str], config: dict[str, object]) -> Any:
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session)
        self.store.set_settings({"agent_tier_models": DISTINCT_TIER_MODELS, **config})
        return runner_mod._build_options(task, "ctx", phase=phase, skills=skills)

    def test_skill_floor_raises_the_runner_model(self) -> None:
        # "testing" starts at the balanced tier (sonnet); an opus skill floor
        # (frontier-ranked) raises it above that baseline.
        options = self._options(
            "testing",
            skills=["architecture-design"],
            config={"agent_skill_models": {"architecture-design": [{"floor": "opus"}]}},
        )
        assert options.model == "opus"

    def test_sentinel_skill_floor_keeps_phase_model(self) -> None:
        options = self._options(
            "requesting_review",
            skills=["code-review"],
            config={"agent_skill_models": {"code-review": []}},
        )
        # requesting_review's cheap phase default stands; the inherit floor is a no-op.
        assert options.model == DISTINCT_TIER_MODELS["cheap"]

    def test_per_tier_effort_reaches_headless_spawn(self) -> None:
        # A frontier phase carries the per-tier effort onto the headless spawn.
        options = self._options(
            "planning",
            skills=[],
            config={"agent_tier_effort": {"frontier": "max"}},
        )
        assert options.effort == "max"

    def test_abstract_skill_floor_does_not_raise_phase_effort(self) -> None:
        options = self._options(
            "testing",
            skills=["architecture-design"],
            config={
                "agent_skill_models": {"architecture-design": [{"floor": "frontier"}]},
                "agent_tier_effort": {"balanced": "high"},
            },
        )
        assert options.model == DISTINCT_TIER_MODELS["frontier"]
        assert options.effort == "high"


class TestProviderChildEnv(TestCase):
    """``_provider_child_env`` pins the Layer-2 credential for a ``claude_sdk`` dispatch.

    DB access: the credential is now built through the config-aware factory
    (``teatree.credential_config``), which reads the ``ConfigSetting`` routing list.
    The empty table yields no override, so the child-env assertions are unchanged —
    ``TestCase`` just provides the DB the (no-op) config read needs.
    """

    def test_subscription_oauth_pins_subscription_and_blanks_api_key(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "ANTHROPIC_API_KEY": "key-y"}):
            env = _provider_child_env(AgentHarnessProvider.SUBSCRIPTION_OAUTH).env

        assert env is not None
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-x"
        assert env["ANTHROPIC_API_KEY"] == ""

    def test_api_key_pins_key_and_blanks_oauth(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "ANTHROPIC_API_KEY": "key-y"}):
            env = _provider_child_env(AgentHarnessProvider.API_KEY).env

        assert env is not None
        assert env["ANTHROPIC_API_KEY"] == "key-y"
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""

    def test_openai_compatible_is_invalid_under_claude_sdk_and_raises(self) -> None:
        # The sole caller of this helper is already scoped to the
        # ClaudeSdkHarness dispatch, so a Layer-2 provider only valid under
        # agent_harness=pydantic_ai reaching here is a cross-layer
        # misconfiguration — it must fail loud, never silently fall through to
        # the ambient env.
        with pytest.raises(CredentialError, match="not valid under agent_harness=claude_sdk"):
            _provider_child_env(AgentHarnessProvider.OPENAI_COMPATIBLE)

    def test_no_explicit_pin_uses_ambient_env(self) -> None:
        # The default (no ConfigSetting row, no env var) resolves to
        # None — no explicit Layer-2 pin, so the ambient environment is used
        # unchanged rather than forcing an eager credential lookup.
        assert _provider_child_env(None).env is None

    def test_the_routed_account_travels_beside_the_env_it_signed(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", ["anthropic/acct-a/oauth"])
        with (
            patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x"}),
            patch("teatree.credential_config.read_rate_limits", side_effect=RateLimitProbeError("offline")),
        ):
            resolved = _provider_child_env(AgentHarnessProvider.SUBSCRIPTION_OAUTH)

        assert resolved.env is not None
        assert (resolved.account, resolved.env["CLAUDE_CODE_OAUTH_TOKEN"]) == (ENV_OAUTH_ACCOUNT, "oauth-x"), (
            "a limit reported later must be attributable to the account this dispatch signed as"
        )

    def test_an_unrouted_dispatch_names_no_account(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x"}):
            assert _provider_child_env(AgentHarnessProvider.SUBSCRIPTION_OAUTH).account == ""


class TestSystemChildEnv(TestCase):
    """``system_child_env`` pins the Layer-2 credential for a SYSTEM ``claude`` pass.

    The dream distiller / eval synthesizer spawn ``claude`` with no Task, so the
    provider is read from GLOBAL config and the credential resolves at global scope.
    DB access: the config read and the credential factory both touch ``ConfigSetting``.
    """

    def test_subscription_oauth_pins_token_at_global_scope(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "ANTHROPIC_API_KEY": "key-y"}):
            env = system_child_env()

        assert env is not None
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-x"
        assert env["ANTHROPIC_API_KEY"] == ""

    def test_api_key_pins_key_at_global_scope_once_the_login_is_spent(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        spend_the_ambient_login()
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "ANTHROPIC_API_KEY": "key-y"}):
            env = system_child_env()

        assert env is not None
        assert env["ANTHROPIC_API_KEY"] == "key-y"
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""

    def test_api_key_pin_rides_the_login_while_it_can_serve(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "ANTHROPIC_API_KEY": "key-y"}):
            env = system_child_env()

        assert env is not None
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-x"
        assert env["ANTHROPIC_API_KEY"] == ""

    def test_no_provider_pin_uses_ambient_env(self) -> None:
        # No ConfigSetting row → no Layer-2 pin → None, so the system ``claude`` turn
        # inherits the ambient auth state unchanged (byte-identical to pre-pinning).
        assert system_child_env() is None

    def test_pydantic_ai_only_provider_falls_back_to_ambient_with_warning(self) -> None:
        # A provider valid only under agent_harness=pydantic_ai must NOT raise here
        # (unlike ``_provider_child_env``, whose caller is claude_sdk-scoped): a system
        # pass spawns ``claude`` on ANY harness, so a valid pydantic_ai deployment keeps
        # its working ambient auth — warned, never broken.
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "openai_compatible")
        with self.assertLogs("teatree.agents._runner_env", level="WARNING") as logs:
            env = system_child_env()

        assert env is None
        assert any("non-claude_sdk lane" in message for message in logs.output)


class TestVerificationPinDoesNotBreakAValidPydanticAiConfig(TestCase):
    """A verification-phase harness pin must not fail a VALID ``pydantic_ai`` config.

    Production reproduction of the recurring factory halt: the deployment configures
    ``agent_harness=pydantic_ai`` + ``agent_harness_provider=anthropic_api`` — a pair
    :meth:`~teatree.config.AgentHarnessProvider.valid_for` accepts, the ``ConfigSetting``
    cross-key write gate admits, and ``resolve_harness`` deliberately passes.
    The stage harness pin then holds the verification phases (``reviewing`` /
    ``requesting_review`` / ``testing``) to ``claude_sdk``, flipping Layer 1 without
    flipping Layer 2 — so the claude_sdk-scoped child-env resolver saw a provider that
    is invalid under the harness it was NOW running and refused every verification
    dispatch, stranding the ticket.
    """

    @pytest.fixture(autouse=True)
    def _isolate_env(self, monkeypatch: pytest.MonkeyPatch, control_store: ControlStore) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
        monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        control_store.set_settings({"agent_skill_models": {}})

    def setUp(self) -> None:
        self.ticket = planned_ticket()
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "anthropic_api")

    def _dispatch(self, phase: str) -> TaskAttempt:
        turn = _success_stream({"summary": "Done", "files_modified": []})
        with _fake_sdk([*turn, *turn]):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            return run_agent(task, phase=phase, overlay_skill_metadata={})

    def test_every_pinned_verification_phase_dispatches(self) -> None:
        for phase in ("reviewing", "requesting_review", "testing"):
            with self.subTest(phase=phase):
                attempt = self._dispatch(phase)
                assert "not valid under agent_harness" not in attempt.error
                assert attempt.exit_code == 0, attempt.error

    def test_the_flipped_layer_2_pin_is_dropped_loudly(self) -> None:
        # Never silent: the operator's Layer-2 pin was made for the CONFIGURED
        # harness, so dropping it for the pinned one is warned, not swallowed.
        with self.assertLogs("teatree.agents.harness_provider", level="WARNING") as logs:
            self._dispatch("testing")
        assert any("anthropic_api" in message and "claude_sdk" in message for message in logs.output)


class TestGenuinelyInvalidHarnessProviderPairStillFailsDispatch(TestCase):
    """The guard must keep firing on a pair no phase pin explains (the control).

    The ``ConfigSetting`` cross-key write gate refuses to STORE an inconsistent
    pair, so the live route for one is the ``T3_*`` env layer — which is exactly how
    this control reaches dispatch.
    """

    @pytest.fixture(autouse=True)
    def _isolate_env(self, monkeypatch: pytest.MonkeyPatch, control_store: ControlStore) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        control_store.set_settings({"agent_skill_models": {}})

    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def _dispatch(self, phase: str, *, harness: str, provider: str) -> TaskAttempt:
        env = {"T3_AGENT_HARNESS": harness, "T3_AGENT_HARNESS_PROVIDER": provider}
        with _fake_sdk(_success_stream({"summary": "Done", "files_modified": []})), patch.dict(os.environ, env):
            session = Session.objects.create(ticket=self.ticket)
            task = Task.objects.create(ticket=self.ticket, session=session)
            return run_agent(task, phase=phase, overlay_skill_metadata={})

    def test_subscription_oauth_under_pydantic_ai_is_refused(self) -> None:
        for phase in ("coding", "testing"):
            with self.subTest(phase=phase):
                attempt = self._dispatch(phase, harness="pydantic_ai", provider="subscription_oauth")
                assert "not valid under agent_harness" in attempt.error
                assert attempt.exit_code != 0

    def test_openai_compatible_under_claude_sdk_is_refused(self) -> None:
        attempt = self._dispatch("coding", harness="claude_sdk", provider="openai_compatible")
        assert "not valid under agent_harness" in attempt.error
        assert attempt.exit_code != 0


class TestResolveDispatchLane:
    """``_resolve_dispatch_lane`` attributes the Layer-2 lane."""

    def test_claude_sdk_with_subscription_pin_is_subscription_lane(self) -> None:
        lane = _resolve_dispatch_lane(ClaudeSdkHarness(), AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        assert lane == TaskAttempt.Lane.SUBSCRIPTION

    def test_claude_sdk_with_api_key_pin_is_metered_lane(self) -> None:
        lane = _resolve_dispatch_lane(ClaudeSdkHarness(), AgentHarnessProvider.API_KEY)
        assert lane == TaskAttempt.Lane.METERED

    def test_claude_sdk_with_no_pin_is_unattributed(self) -> None:
        # The ambient-credential default: whichever credential the
        # ``claude`` CLI's own login state resolves is not observable here.
        assert _resolve_dispatch_lane(ClaudeSdkHarness(), None) == ""

    def test_pydantic_ai_is_always_metered(self) -> None:
        # the OpenAI-compatible backend BYOK is the only Layer-2 provider valid under
        # agent_harness=pydantic_ai — always metered, no pin needed.
        assert _resolve_dispatch_lane(PydanticAiHarness(), None) == TaskAttempt.Lane.METERED
        assert _resolve_dispatch_lane(PydanticAiHarness(), AgentHarnessProvider.OPENAI_COMPATIBLE) == (
            TaskAttempt.Lane.METERED
        )


class TestRunHeadlessRecordsLane(TestCase):
    """``run_agent`` stamps the resolved Layer-2 lane onto the recorded attempt."""

    def test_explicit_subscription_pin_is_recorded(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session)
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        with (
            _fake_sdk(_success_stream(result)),
            patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x"}),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert attempt.lane == "subscription"

    def test_no_pin_leaves_lane_unattributed(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session)
        with _fake_sdk(_success_stream(result)):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert attempt.lane == ""


class TestDriveClaimMarker(TestCase):
    """``run_agent`` drives inside ``drive_claim``.

    ``reclaim_orphaned_claims`` / ``reap_stale_claims`` run in the ``loops_tick`` subprocess,
    where the in-memory ``driving`` registry is always empty — the persisted
    ``owner_driving_since`` is the only evidence that reaches them. Observed mid-drive at the
    seam the wrapper wraps: the assertion is that the marker is on the row WHILE the agent
    runs, which is exactly what stripping the wrapper takes away.
    """

    @staticmethod
    def _task() -> Task:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session)

    @staticmethod
    def _stored_marker(task: Task) -> Any:
        return Task.objects.filter(pk=task.pk).values_list("owner_driving_since", flat=True).first()

    def test_the_row_carries_the_drive_marker_while_the_agent_runs(self) -> None:
        result = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
        task = self._task()
        observed: list[Any] = []
        real_drive = runner_mod._run_agent

        def _observing_drive(driven: Task, **kwargs: Any) -> TaskAttempt:
            observed.append(self._stored_marker(driven))
            return real_drive(driven, **kwargs)

        with _fake_sdk(_success_stream(result)), patch.object(runner_mod, "_run_agent", _observing_drive):
            run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(observed) == 1
        assert observed[0] is not None

    def test_the_marker_is_cleared_when_the_drive_raises(self) -> None:
        """The ``finally``: a drive that dies still releases the row to ordinary recovery."""
        task = self._task()

        def _boom(*_args: Any, **_kwargs: Any) -> TaskAttempt:
            msg = "drive died"
            raise RuntimeError(msg)

        with patch.object(runner_mod, "_run_agent", _boom), pytest.raises(RuntimeError, match="drive died"):
            run_agent(task, phase="coding", overlay_skill_metadata={})

        assert self._stored_marker(task) is None


class TestTheCheapTierSendsTheLeversItsHaikuTakes(TestCase):
    def test_a_cheap_phase_spawns_haiku_5_5_with_adaptive_thinking_and_xhigh(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

        options = runner_mod._build_options(task, "ctx", phase="requesting_review", skills=[])

        assert (options.model, options.thinking, options.effort) == ("claude-haiku-5-5", {"type": "adaptive"}, "xhigh")

    def test_a_cheap_phase_on_haiku_4_5_sends_neither_thinking_nor_effort(self) -> None:
        bound_control_store(self).set_setting("agent_tier_models", {"cheap": "claude-haiku-4-5"})
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

        options = runner_mod._build_options(task, "ctx", phase="requesting_review", skills=[])

        assert (options.model, options.thinking, options.effort) == ("claude-haiku-4-5", None, None)
