from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from teatree.agent_sandbox.demand import run_places
from teatree.agent_sandbox.pod_roster import peer_pods
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.deploy_roles import in_control_plane
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.seam_default.credentials import FACTORY_OVERLAY

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Mapping, Sequence

    from claude_agent_sdk import ClaudeAgentOptions

    from teatree.agents.attempt_recorder import AttemptUsage
    from teatree.agents.harness import Harness
    from teatree.agents.lane_b.isolated_shell import IsolatedShell
    from teatree.agents.round_ceiling import RoundCeiling
    from teatree.config.agent_spawn import AgentRouteCandidate
    from teatree.core.answering.appliers import AnswerReader
    from teatree.core.backend_factory import OverlayBackends
    from teatree.core.forge_push_refs import BranchRef
    from teatree.core.forge_push_verdict import PushVerdict
    from teatree.core.managers_admission import RunPlaces
    from teatree.core.managers_task_claim import ClaimCandidate
    from teatree.core.models import Task, TaskAttempt, Worktree
    from teatree.core.models.scanner_fault import ScannerFault
    from teatree.incidents.requeue_preflight import RouteSelector, RouteSweep
    from teatree.loop.scanners.issue_intake import IssueIntakeScanner
    from teatree.loop.self_improve.detectors.base import DetectorReport, SelfImproveDetector
    from teatree.scan_signal import Scanner
    from teatree.types import ScannerError
    from teatree.utils.git_forge import ForgeGit

TOKEN_BRAKES_APPLY = False


def _dispatch() -> ModuleType:
    from teatree.agent_sandbox import dispatch

    return dispatch


def _push_gates() -> ModuleType:
    from teatree.started_tickets import push_seam

    return push_seam


def _eval_slot() -> ModuleType:
    from teatree.agent_sandbox import eval_slot

    return eval_slot


def _quality_jobs() -> ModuleType:
    from teatree.agent_sandbox import quality_jobs

    return quality_jobs


def _adoption() -> ModuleType:
    from teatree.started_tickets import adoption

    return adoption


def _run_context() -> ModuleType:
    from teatree.agent_sandbox import run_context

    return run_context


class AgentSandbox:
    @staticmethod
    def sandboxed_options(options: "ClaudeAgentOptions") -> "ClaudeAgentOptions":
        return _dispatch().sandboxed_options(options)

    @staticmethod
    def spawn_seat(wait_seconds: float) -> AbstractContextManager[None]:
        return _dispatch().SlotSeats.spawn(wait_seconds)

    @staticmethod
    def prompt_scratch() -> str | None:
        return _dispatch().SandboxPaths.prompt_scratch()

    @staticmethod
    def bridged_mcp(options: "ClaudeAgentOptions") -> None:
        _dispatch().bridged_mcp(options)

    @staticmethod
    @contextmanager
    def sandbox_run(task: "Task", *, attempt_of_run: Callable[[], "TaskAttempt | None"]) -> Generator[None]:
        _adoption().record_checkouts(task.ticket)
        try:
            with _dispatch().sandbox_run(task, attempt_of_run=attempt_of_run):
                yield
        finally:
            _adoption().record_checkouts(task.ticket)

    @staticmethod
    def handoff_store(default: Path) -> Path:
        return _dispatch().SandboxPaths.handoff_store(default)

    @staticmethod
    def capacity_park(task: "Task", harness: "Harness") -> "TaskAttempt | None":
        return _dispatch().capacity_park(task, harness)

    @staticmethod
    def seat_gate() -> "Callable[[ClaimCandidate], str]":
        return _dispatch().SlotSeats.gate()

    @staticmethod
    def lost_seat(error: BaseException) -> bool:
        return _dispatch().SlotSeats.lost(error)

    @staticmethod
    def run_without_grant(task: "Task", usage: "AttemptUsage | None") -> "TaskAttempt | None":
        return _dispatch().run_without_grant(task, usage)

    @staticmethod
    def isolated_shell(task_id: int | None) -> "IsolatedShell | None":
        return _dispatch().isolated_shell(task_id)

    @staticmethod
    def isolation_refusal(phase: str | None) -> str | None:
        return _dispatch().isolation_refusal(phase)

    @staticmethod
    def runs_evals_here() -> bool:
        return in_control_plane()

    @staticmethod
    def eval_credential(credential: str | None) -> str | None:
        return _eval_slot().pinned_credential(credential)

    @staticmethod
    def eval_scratch() -> Path | None:
        return _eval_slot().scratch_root()

    @staticmethod
    def refuse_eval_scenario(features: "Sequence[str]") -> None:
        _eval_slot().refuse_scenario(features)

    @staticmethod
    def eval_options(options: "ClaudeAgentOptions") -> "ClaudeAgentOptions":
        return _eval_slot().slot_options(options)

    @staticmethod
    def eval_seat(run_seconds: float) -> AbstractContextManager[None]:
        return _eval_slot().seat(run_seconds)

    @staticmethod
    def serve_bridge() -> None:
        _dispatch().serve_bridge()

    @staticmethod
    def push_verdict(repo: str, *, branch: "BranchRef", forge: "ForgeGit", gates_waived: bool = False) -> "PushVerdict":
        return _push_gates().push_verdict(repo, branch=branch, forge=forge, gates_waived=gates_waived)

    @staticmethod
    def gate_hooks_verdict(repo: str, *, verb: str, message: str = "") -> "PushVerdict | None":
        return _push_gates().gate_hooks_verdict(repo, verb=verb, message=message)

    @staticmethod
    def push_seam() -> ModuleType:
        return _push_gates()

    @staticmethod
    def worktree_in_run(cwd: str) -> "Worktree | None":
        return _run_context().worktree_in_run(cwd)

    @staticmethod
    def quality_job(tool: str, repo: Path, *, head: str, base: str) -> tuple[int, str]:
        return _quality_jobs().QualityJobs.run(tool, repo, head=head, base=base)


class SessionGuardStops:
    @staticmethod
    def stop_reason(handoff: str) -> tuple[str, bool]:
        from teatree.session_guard.session_guard import guard_stop_reason

        return guard_stop_reason(handoff), False


class RouteFallback:
    @staticmethod
    def failed_candidates(task: "Task", candidates: "Sequence[AgentRouteCandidate]") -> dict[int, int]:
        from teatree.incidents.route_fallback import failed_route_candidates

        return failed_route_candidates(task, candidates)


class Requeue:
    @staticmethod
    def route_for_task(
        task: "Task", attempt: "TaskAttempt | None", select_route: "RouteSelector"
    ) -> "RouteSweep | None":
        from teatree.incidents.requeue_preflight import route_for_task

        return route_for_task(task, attempt, select_route)

    @staticmethod
    def facts(
        task: "Task", attempt: "TaskAttempt | None", select_route: "RouteSelector"
    ) -> "AbstractContextManager[None]":
        from teatree.incidents.requeue_preflight import requeue_facts

        return requeue_facts(task, attempt, select_route)


class _DispatchScanners:
    @staticmethod
    def factory_wide() -> "list[Scanner]":
        from teatree.started_tickets import landing_round_trigger
        from teatree.ticket_intake import factory_presence
        from teatree.user_secrets import claude_relogin

        return [
            claude_relogin.ClaudeLoginRenewalScanner(),
            landing_round_trigger.LandingRoundTrigger(),
            factory_presence.FactoryPresenceScanner(),
        ]

    @staticmethod
    def idle_with_pending() -> "list[Scanner]":
        from teatree.incidents import idle_with_pending

        return [idle_with_pending.IdleWithPendingScanner()]


class _Incidents:
    @staticmethod
    def record_scanner_failure(label: str, error_class: str, detail: str) -> None:
        from teatree.incidents import scanner_faults

        scanner_faults.record_scanner_failure(label, error_class, detail)

    @staticmethod
    def scanner_faulted(label: str, exc: "ScannerError", overlay: str) -> None:
        from teatree.incidents import scanner_faults

        scanner_faults.notify_scanner_fault(label, exc, overlay)

    @staticmethod
    def unexplained_scanner_faults(cutoff: "dt.datetime") -> "list[ScannerFault]":
        from teatree.incidents import scanner_faults

        return scanner_faults.unexplained_scanner_faults(cutoff)


class _DefaultRuntimeHooks(RuntimeHooks):
    """Run-time concern (services, tests, probes), routed to the runtime collaborator."""

    agent_sandbox = AgentSandbox()
    dispatch_scanners = _DispatchScanners()
    incidents = _Incidents()
    requeue = Requeue()
    route_fallback = RouteFallback()
    session_guard = SessionGuardStops()
    always_followed_gitlab_projects = staticmethod(bot_authored_slugs)
    process_table_peers = staticmethod(peer_pods)

    @property
    def token_brakes_apply(self) -> bool:
        return TOKEN_BRAKES_APPLY

    @staticmethod
    def instance_name() -> str:
        from teatree.ticket_intake.factory_instance import this_box

        return this_box()

    @staticmethod
    def admission_capacity() -> "RunPlaces | None":
        return run_places()

    @staticmethod
    def agent_env(task: "Task") -> dict[str, str]:
        from teatree.started_tickets.ticket_identity import agent_room_env

        return agent_room_env(task.ticket_id)

    @staticmethod
    def answer_appliers() -> "dict[str, AnswerReader]":
        from teatree.colleague_review import first_review_request
        from teatree.core.answering.appliers import OutsideWriteWindow, ReadElsewhere, ReadsGitFirst
        from teatree.core.models.blocked_step import RECOVERY_MARKER_PREFIX
        from teatree.core.review.mr_state_question import MR_STATE_PREFIX
        from teatree.loop import own_mr_fix_rounds
        from teatree.loops.dream import lesson_digest
        from teatree.merge_critic import critic_refusals, critic_rounds
        from teatree.merge_gates import merge_ask, renovate_fix
        from teatree.owner_asks import cards, filing_cards
        from teatree.smoke import smoke_followup, smoke_short_tier
        from teatree.started_tickets import admin_answer, asks, ci_definition, e2e_waiver, push_answers, push_asks
        from teatree.ticket_intake import intake_start_gate
        from teatree.types import AdminCardKind
        from teatree.user_secrets import claude_relogin

        return {
            AdminCardKind.DREAM_LESSON: lesson_digest.apply_answer,
            AdminCardKind.MERGE_ASK: merge_ask.apply_answer,
            # a model may read the admin's words first, and a refine waits on the live session
            intake_start_gate.START_PREFIX: OutsideWriteWindow(intake_start_gate.apply_answer_row),
            smoke_followup.CARD_PREFIX: smoke_followup.apply_answer_row,
            smoke_short_tier.CARD_PREFIX: smoke_short_tier.apply_answer,
            # the post command reads the forge before it writes, and claims each request itself
            MR_STATE_PREFIX: OutsideWriteWindow(first_review_request.apply_post_answer),
            e2e_waiver.CARD_PREFIX: ReadsGitFirst(e2e_waiver.apply_answer_row, e2e_waiver.read_answer_git),
            ci_definition.CI_PREFIX: push_answers.apply_ci_answer,
            push_asks.GATES_PREFIX: push_answers.apply_gates_answer,
            own_mr_fix_rounds.CARD_PREFIX: own_mr_fix_rounds.apply_answer,
            renovate_fix.CARD_PREFIX: renovate_fix.apply_answer,
            cards.MARKER_PREFIX: cards.apply_answer,
            filing_cards.FILING_MARKER_PREFIX: filing_cards.apply_answer,
            critic_refusals.CARD_PREFIX: ReadElsewhere(critic_refusals.apply_run_again_answers),
            critic_rounds.CARD_PREFIX: ReadElsewhere(critic_rounds.apply_answers),
            asks.ASK_PREFIX: ReadElsewhere(asks.unapplied_answers),
            RECOVERY_MARKER_PREFIX: ReadElsewhere(admin_answer.affirmative),
            claude_relogin.CARD_PREFIX: ReadElsewhere(claude_relogin.renew),
        }

    @staticmethod
    def arm_session_guard(task: "Task", options: "ClaudeAgentOptions", harness: "Harness") -> "RoundCeiling":
        from teatree.session_guard.session_guard import arm_session_guard as arm

        return arm(task, options, harness)

    @staticmethod
    def doctor_checks() -> list[Callable[[], bool]]:
        from teatree.started_tickets import report
        from teatree.ticket_intake import factory_instance

        return [report.doctor_check, factory_instance.doctor_check]

    @staticmethod
    def intake_notice_scanners(scanner: "IssueIntakeScanner") -> "list[Scanner]":
        from teatree.started_tickets import intake_notice

        return [
            intake_notice.IntakeNoticeScanner(
                host=scanner.host, overlay_name=FACTORY_OVERLAY, limit=scanner.max_concurrent
            )
        ]

    @staticmethod
    def keep_interrupted_work(task: "Task", *, attempt: "TaskAttempt | None") -> bool:
        from teatree.started_tickets import interrupted_push

        return interrupted_push.keep(task, attempt=attempt).startswith(interrupted_push.QUEUED)

    @staticmethod
    def set_aside_leftovers(path: str, ticket_pk: int) -> bool:
        from teatree.started_tickets import interrupted_push

        return interrupted_push.set_aside_leftovers(path, ticket_pk)

    @staticmethod
    def unpublished_work(path: str, branch: str) -> str:
        from teatree.started_tickets import stranded

        return stranded.Checkout(Path(path), branch).unpublished_reason()

    @staticmethod
    def leaks_into_live_spans(span_folder: Path) -> bool:
        from teatree.box_probe import telemetry_ledger

        return telemetry_ledger.leaks_into_live_spans(span_folder)

    @staticmethod
    def loop_ticket_overlay() -> str:
        from teatree.ticket_intake import work_item_routing

        return work_item_routing.factory_overlay()

    @staticmethod
    def memory_evidence(report: "DetectorReport") -> str:
        from teatree.box_probe import box_pressure_evidence

        return box_pressure_evidence.ticket_evidence(report)

    @staticmethod
    def self_improve_detectors() -> "list[SelfImproveDetector]":
        from teatree.incidents import factory_health, grant_delivery

        return [factory_health.FactoryHealthIncidentDetector(), grant_delivery.GrantDeliveryIncidentDetector()]

    @staticmethod
    def stuck_ticket_sweep() -> int:
        from teatree.started_tickets import sweep

        return sweep.run()

    @staticmethod
    def scheduled_smoke(backend: "OverlayBackends") -> "list[Scanner]":
        from teatree.smoke import smoke_trigger

        return smoke_trigger.scheduled_scanners(backend)

    @staticmethod
    def smoke_start_refusal() -> str:
        from teatree.smoke import smoke_status

        return smoke_status.start_refusal()

    @staticmethod
    def replayed_jobs() -> "Mapping[str, frozenset[str]]":
        from teatree.source_activity.job_reactions import REPLAYED_JOBS

        return REPLAYED_JOBS
