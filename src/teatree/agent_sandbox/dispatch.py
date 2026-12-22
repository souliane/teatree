"""One run's dispatch to a slot: the grant and snapshot it carries, and the options and files that point at the slot."""

import logging
import os
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from claude_agent_sdk import ClaudeAgentOptions, ProcessError
from django.db import transaction
from django.utils import timezone

from teatree.agent_sandbox.bridge import (
    BRIDGE_DIR_SETTING,
    GRANTS_DIR_NAME,
    BridgeConfig,
    ensure_serving,
    image_source_tree,
    is_serving,
)
from teatree.agent_sandbox.bridge_client import RUN_TOKEN_SETTING
from teatree.agent_sandbox.capability_check import capability_park
from teatree.agent_sandbox.client import EX_TEMPFAIL
from teatree.agent_sandbox.demand import run_sockets_root
from teatree.agent_sandbox.dispatch_scope import GrantWithheld, RunScope
from teatree.agent_sandbox.dispatch_settlement import park_dispatch
from teatree.agent_sandbox.e2e_exemption import e2e_exemption_of, not_applicable
from teatree.agent_sandbox.e2e_login import E2eLoginMissingError
from teatree.agent_sandbox.e2e_login_refusal import HandedLogin, record_refused_run, refused_dispatch
from teatree.agent_sandbox.e2e_tenant import E2eTenantUnavailableError, e2e_tenant_for
from teatree.agent_sandbox.env_scope import (
    DEFAULT_RUNS_DIR,
    E2E_LOGIN_SETTING,
    E2E_TENANT_SETTING,
    NOT_HANDED_SETTING,
    RUNS_DIR_SETTING,
)
from teatree.agent_sandbox.grant_delivery import GRANT_RETRIES, RETRY_SECONDS, settle_grant_loss, wake_grant_waits
from teatree.agent_sandbox.grants import GrantBook, GrantScope, token_hash
from teatree.agent_sandbox.job_env import seat_env, with_named_conversation
from teatree.agent_sandbox.job_placement import JobPlacement
from teatree.agent_sandbox.own_places import READS_SETTING
from teatree.agent_sandbox.placement import LEASE_PREFIX, CaptureLimits, NoIdleSlotError, Seat, SeatPool, SeatWaitError
from teatree.agent_sandbox.ref_prefetch import refs_park
from teatree.agent_sandbox.refusals import RefusalJournal
from teatree.agent_sandbox.run_context import RUN_CONTEXT_SETTING, run_context_file
from teatree.agent_sandbox.run_grants import run_grants_for
from teatree.agent_sandbox.run_places import clones_a_plan_reads, grant_the_runs_places
from teatree.agent_sandbox.worker_lane import (
    NO_CONFINED_FILE_TOOLS,
    NO_ISOLATED_SLOT,
    NO_SEAT,
    SlotShell,
    worker_lane_admission,
)
from teatree.agents.attempt_recorder import AttemptUsage
from teatree.agents.coordinator_capabilities import serve_flags_for_task
from teatree.agents.harness import Harness
from teatree.agents.lane_b.confined_files import file_tools_confined
from teatree.agents.live_binding import bound_mailbox_env
from teatree.agents.runner_watchdog import WATCHDOG_MAX_RUNTIME_SECONDS
from teatree.core.agent_admission import agent_admission_verdict, claim_run_places, deterministic_claim_available
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.deterministic_phases import deterministic_phase_runner
from teatree.core.factory.start_denial import start_denial
from teatree.core.managers_admission import LoopPlace
from teatree.core.mcp_registration import TEATREE_MCP_SERVER_NAME
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_DUTIES
from teatree.core.modelkit.loop_runs import active_loop_run_kind, periodic_loop_kind
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import LIMIT_PARKED_PREFIX, LoopLease, Task, TaskAttempt, Ticket
from teatree.core.models.ticket_checkouts import ticket_worktrees
from teatree.core.overlay_loader import get_all_overlays
from teatree.deploy_layout import LAUNCHER_DIRECTORY
from teatree.deploy_roles import in_control_plane
from teatree.mcp.bridged import serve_bridged_run
from teatree.mcp.run_scope import ticket_references
from teatree.ops.models import RunGrantDelivery
from teatree.utils.env import environ

if TYPE_CHECKING:
    from claude_agent_sdk.types import McpStdioServerConfig

    from teatree.core.managers_task_claim import ClaimCandidate

logger = logging.getLogger(__name__)

OVERLAY_NAME_SETTING = "T3_OVERLAY_NAME"
CONTEXT_DIRECTORY = "context"
HANDOFF_DIRECTORY = "handoff"
IDLE_POLL_SECONDS = 0.5
LIFETIME_MARGIN_SECONDS = 900
TASK_OWNER = "task:"
HOLD_OWNER = "hold:"
SPAWN_OWNER = "spawn:"
#: The longest a CLI turn the worker starts outside a task run waits for a seat; its caller's own limit may be shorter.
SPAWN_WAIT_SECONDS = 120.0
#: The lease of that seat; the turn releases it when its child ends, so this bounds only a worker that died mid-turn.
SPAWN_LEASE_SECONDS = 1800
TOKENLESS_RETRY_REASON = "a bridge request without a token named this checkout"


class SandboxPaths:
    @staticmethod
    def runs_dir() -> Path:
        return Path(os.environ.get(RUNS_DIR_SETTING, DEFAULT_RUNS_DIR))

    @staticmethod
    def launcher(name: str) -> str:
        return str(image_source_tree(os.environ) / LAUNCHER_DIRECTORY / name)

    @staticmethod
    def prompt_scratch() -> str | None:
        if not in_control_plane():
            return None
        SandboxPaths.runs_dir().mkdir(parents=True, exist_ok=True)
        return str(SandboxPaths.runs_dir())

    @staticmethod
    def handoff_store(default: Path) -> Path:
        if not in_control_plane():
            return default
        store = SandboxPaths.runs_dir() / HANDOFF_DIRECTORY
        store.mkdir(parents=True, exist_ok=True)
        return store


class RunGrant:
    @staticmethod
    def overlay_pin(ticket: Ticket) -> dict[str, str]:
        return {OVERLAY_NAME_SETTING: ticket.overlay} if ticket.overlay in get_all_overlays() else {}


def served_bridge_config() -> BridgeConfig:
    return replace(BridgeConfig.from_env(os.environ), mailbox_env=bound_mailbox_env, serve_mcp=serve_bridged_run)


def serve_bridge() -> None:
    if not in_control_plane():
        return
    try:
        ensure_serving(served_bridge_config())
    except Exception as exc:
        logger.exception(
            "the agent bridge could not start (%s); each dispatch tries again and the box probe reports it",
            type(exc).__name__,
        )
    else:
        wake_grant_waits()


@contextmanager
def sandbox_run(task: Task, *, attempt_of_run: Callable[[], TaskAttempt | None] = lambda: None) -> Generator[None]:
    if not in_control_plane():
        yield
        return
    config = served_bridge_config()
    try:
        ensure_serving(config)
    except OSError as exc:
        with GrantWithheld(f"the agent bridge is not serving ({exc})", deferred=True).entered():
            yield
        return
    lifetime = WATCHDOG_MAX_RUNTIME_SECONDS + LIFETIME_MARGIN_SECONDS
    exemption = e2e_exemption_of(task)
    try:
        tenant = "" if exemption else e2e_tenant_for(task)
        grants = run_grants_for(task, tenant)
    except (E2eTenantUnavailableError, E2eLoginMissingError) as exc:
        with GrantWithheld(str(exc), deferred=False).entered():
            yield
        return
    checkouts = tuple(str(Path(path).resolve()) for row in ticket_worktrees(task.ticket) if (path := row.worktree_path))
    with run_context_file(SandboxPaths.runs_dir() / CONTEXT_DIRECTORY, task.ticket) as snapshot:
        try:
            token = config.grants.mint(
                task_id=task.pk,
                mcp_flags=serve_flags_for_task(task),
                lifetime_seconds=lifetime,
                env=RunGrant.overlay_pin(task.ticket),
                scope=GrantScope(ticket_references(task.ticket), task.phase, task.ticket.pk, checkouts),
            )
        except OSError as exc:
            with GrantWithheld(f"the run's bridge grant could not be minted ({exc})", deferred=False).entered():
                yield
            return
        digest = token_hash(token)
        RunGrantDelivery.objects.record_minted(task, digest)
        run = RunScope(
            token,
            snapshot,
            e2e_login=grants.login,
            e2e_tenant=tenant,
            e2e_exemption=exemption,
            not_handed=grants.left_out,
            bridge_directory=config.directory,
            seat=SlotSeats.seat_of(f"{TASK_OWNER}{task.pk}"),
            reads=clones_a_plan_reads(task, checkouts),
        )
        try:
            with run.entered():
                yield
        finally:
            config.grants.revoke(token)
            _record_delivery(task, run, digest, attempt_of_run())


def _record_delivery(task: Task, run: RunScope, digest: str, attempt: TaskAttempt | None) -> None:
    if run.delivered_at is not None:
        RunGrantDelivery.objects.mark_delivered(digest, datetime.fromtimestamp(run.delivered_at, tz=UTC))
    if attempt is not None:
        RunGrantDelivery.objects.attach_attempt(digest, attempt)
        if run.not_handed:
            attempt.result = {**attempt.result, "logins_not_handed": list(run.not_handed)}
            attempt.save(update_fields=["result"])
    record_refused_run(task, attempt, HandedLogin.of_run(run.e2e_tenant, run.e2e_login))


_holder: ContextVar[str | None] = ContextVar("factory_agent_seat_holder", default=None)
_held_seat: ContextVar[Seat | None] = ContextVar("factory_agent_held_seat", default=None)


class SlotSeats:
    """One durable lease per slot: a seat is promised to a task, a push or a probe and freed when its holder ends."""

    @staticmethod
    def _task_holders() -> list[int]:
        owners = {value for value in SlotSeats.holders().values() if value.startswith(TASK_OWNER)}
        live = Task.objects.filter(status=Task.Status.CLAIMED, lease_expires_at__gt=timezone.now()).values_list(
            "pk", "phase"
        )
        for owner in owners - {f"{TASK_OWNER}{pk}" for pk, _ in live}:
            SlotSeats.release(owner)
        # Deterministic work occupies a measured place without leasing a pod.
        return [
            pk for pk, phase in live if f"{TASK_OWNER}{pk}" in owners or deterministic_phase_runner(phase) is not None
        ]

    @staticmethod
    def seat_of(owner: str) -> Seat | None:
        now = timezone.now()
        lease = LoopLease.objects.filter(name__startswith=LEASE_PREFIX, owner=owner, lease_expires_at__gt=now).first()
        if lease is None or lease.lease_expires_at is None:
            return None
        return Seat(lease.name, owner, max(1, int((lease.lease_expires_at - now).total_seconds())))

    @staticmethod
    def holders(names: list[str] | None = None) -> dict[str, str]:
        live = LoopLease.objects.filter(name__startswith=LEASE_PREFIX, lease_expires_at__gt=timezone.now()).exclude(
            owner=""
        )
        if names is not None:
            live = live.filter(name__in=names)
        return dict(live.values_list("name", "owner"))

    @staticmethod
    @transaction.atomic
    def promise(owner: str, *, lease_seconds: int, pool: SeatPool = SeatPool.RUNS, kind: str | None = None) -> bool:
        """Serialize the count and claim across pod sizes and across changes to the governor's decision."""
        if pool is SeatPool.LOOP and kind is None:
            return False
        advisory_transaction_lock(LEASE_PREFIX)
        booked = SlotSeats._task_holders()
        holders = SlotSeats.holders()
        for name, holder in holders.items():
            if owner == holder:
                return pool.owns(name)
        names = pool.lease_names(kind=kind)
        task = owner.startswith(TASK_OWNER)
        places = claim_run_places() if task else None
        if task and places is None:
            return False
        free = pool.free_places(names, holders, places=places)
        if free <= 0:
            return False
        if places is not None and pool not in {SeatPool.COORDINATOR, SeatPool.LOOP}:
            task_pk = int(owner.removeprefix(TASK_OWNER))
            allowance = places.admission_pool(len(names))
            if not allowance.can_claim(task_pk, timezone.now(), holders=booked, free=free):
                return False
        return any(
            LoopLease.objects.acquire(name, owner=owner, lease_seconds=lease_seconds)
            for name in pool.eligible(names)
            if name not in holders
        )

    @staticmethod
    def release(owner: str) -> None:
        LoopLease.objects.filter(name__startswith=LEASE_PREFIX, owner=owner).update(
            owner="", acquired_at=None, lease_expires_at=None
        )

    @staticmethod
    def _promise_direct(owner: str, lease_seconds: int, pool: SeatPool, kind: str | None) -> bool:
        if kind is None:
            return SlotSeats.promise(owner, lease_seconds=lease_seconds, pool=pool)
        phases = LOOP_RUN_DUTIES[kind].phases
        if refusal := agent_admission_verdict().loop_denial(phases[0] if phases else ""):
            raise NoIdleSlotError.under(run_sockets_root(os.environ), because=refusal)
        with LoopPlace.locked(kind) as peril:
            if peril:
                raise NoIdleSlotError.under(run_sockets_root(os.environ), because="a host peril is recorded")
            return SlotSeats.promise(owner, lease_seconds=lease_seconds, pool=pool, kind=kind)

    @staticmethod
    @contextmanager
    def held(
        owner: str, *, lease_seconds: int, wait_seconds: float = 0.0, pool: SeatPool | None = None
    ) -> Generator[None]:
        if not in_control_plane():
            yield
            return
        try:
            kind = active_loop_run_kind() if pool in {None, SeatPool.RUNS, SeatPool.LOOP} else None
        except ValueError as exc:
            raise NoIdleSlotError.under(run_sockets_root(os.environ), because=str(exc)) from exc
        pool = SeatPool.LOOP if kind else pool or SeatPool.RUNS
        deadline = time.monotonic() + wait_seconds
        while not SlotSeats._promise_direct(owner, lease_seconds, pool, kind):
            if time.monotonic() >= deadline:
                raise SeatWaitError.under(run_sockets_root(os.environ), waited=wait_seconds)
            time.sleep(IDLE_POLL_SECONDS)
        marker, seat_marker = _holder.set(owner), _held_seat.set(SlotSeats.seat_of(owner))
        try:
            yield
        finally:
            _held_seat.reset(seat_marker)
            _holder.reset(marker)
            SlotSeats.release(owner)

    @staticmethod
    @contextmanager
    def spawn(wait_seconds: float) -> Generator[None]:
        """Hold a seat for a ``claude`` turn the worker starts outside a task run, before the turn's event loop.

        The lease is read and written here, in a synchronous frame, because the database refuses calls from inside
        a running event loop. A task run carries the seat its claim was promised and a held seat is reused, so
        neither takes a second one. With every seat busy it waits at most *wait_seconds* (never past
        ``SPAWN_WAIT_SECONDS``).
        """
        if not in_control_plane() or RunScope.current() is not None or _held_seat.get() is not None:
            yield
            return
        owner = f"{SPAWN_OWNER}{uuid4().hex}"
        wait = min(max(wait_seconds, 0.0), SPAWN_WAIT_SECONDS)
        with SlotSeats.held(owner, lease_seconds=SPAWN_LEASE_SECONDS, wait_seconds=wait):
            yield

    @staticmethod
    def capture(
        command: Sequence[str],
        *,
        cwd: Path,
        limits: CaptureLimits,
        env: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        source = os.environ if environ is None else environ
        if _holder.get() is not None:
            return SlotSeats._on_seat(source).capture(command[0], command[1:], cwd=cwd, limits=limits, env=env)
        owner = f"{HOLD_OWNER}{uuid4().hex}"
        with SlotSeats.held(owner, lease_seconds=_lease_seconds(limits), wait_seconds=limits.wait_seconds):
            return SlotSeats._on_seat(source).capture(command[0], command[1:], cwd=cwd, limits=limits, env=env)

    @staticmethod
    def capture_job(
        command: Sequence[str], *, cwd: Path, limits: CaptureLimits, run_name: str, hooks: bool
    ) -> tuple[int, str]:
        """Run one of the worker's own jobs on a seat of the jobs' pool, never on an agent's seat, even one held."""
        owner = f"{HOLD_OWNER}{uuid4().hex}"
        pool = SeatPool.JOBS if hooks else SeatPool.JOBS_BESIDE_HOOKS
        with SlotSeats.held(owner, lease_seconds=_lease_seconds(limits), wait_seconds=limits.wait_seconds, pool=pool):
            placement = replace(SlotSeats._on_seat(os.environ), run_name=run_name)
            return placement.capture(command[0], command[1:], cwd=cwd, limits=limits)

    @staticmethod
    def _on_seat(source: Mapping[str, str]) -> JobPlacement:
        return JobPlacement.from_env({**source, **seat_env(_held_seat.get())})

    @staticmethod
    def capture_on(
        seat: Seat, command: Sequence[str], *, cwd: Path, limits: CaptureLimits, env: Mapping[str, str] | None = None
    ) -> tuple[int, str]:
        placement = JobPlacement.from_env({**environ(), **seat_env(seat)})
        return placement.capture(command[0], command[1:], cwd=cwd, limits=limits, env=env)

    @staticmethod
    def lost(error: BaseException) -> bool:
        return isinstance(error, ProcessError) and error.exit_code == EX_TEMPFAIL

    @staticmethod
    def pool_of(task: "ClaimCandidate") -> SeatPool:
        """The coordinator and each loop kind take places of their own, so no run waits behind another pool's."""
        if is_resident_coordinator(task):
            return SeatPool.COORDINATOR
        return SeatPool.of_phase(task.phase, loop_duty=task.loop_duty)

    @staticmethod
    def has_room(pool: SeatPool = SeatPool.RUNS, *, kind: str | None = None) -> bool:
        """Whether a task's run would get a seat of *pool* now."""
        names = pool.lease_names(kind=kind)
        SlotSeats._task_holders()
        return (places := claim_run_places()) is not None and pool.free_places(
            names, SlotSeats.holders(), places=places
        ) > 0

    @staticmethod
    def gate() -> Callable[["ClaimCandidate"], str]:
        """Reap orphaned Jobs once, outside the claim's transaction; the returned check runs inside it."""
        if not in_control_plane():
            return lambda _task: ""
        placement = JobPlacement.from_env({**environ(), **seat_env(None)})
        SlotSeats._task_holders()
        placement.reap_orphans(SlotSeats.holders)
        lease_seconds = WATCHDOG_MAX_RUNTIME_SECONDS + LIFETIME_MARGIN_SECONDS

        def promised(task: "ClaimCandidate") -> str:
            advisory_transaction_lock(LEASE_PREFIX)
            if refusal := start_denial(task, claiming=True):
                return refusal
            if deterministic_phase_runner(task.phase) is not None:
                granted = deterministic_claim_available(task)
            else:
                granted = SlotSeats.promise(
                    f"{TASK_OWNER}{task.pk}",
                    lease_seconds=lease_seconds,
                    pool=SlotSeats.pool_of(task),
                    kind=periodic_loop_kind(task.phase, task.loop_duty),
                )
            return "" if granted else str(NoIdleSlotError.under(placement.root))

        return promised


def _grant_problem() -> tuple[RunGrantDelivery.Outcome, str] | None:
    outcome = RunGrantDelivery.Outcome
    if (withheld := GrantWithheld.current()) is not None:
        return (outcome.DEFERRED if withheld.deferred else outcome.NOT_DELIVERED), withheld.reason
    if (run := RunScope.current()) is None:
        return outcome.NOT_DELIVERED, "this dispatch has no run scope, so no bridge grant was minted for it"
    config = BridgeConfig.from_env(os.environ)
    if not is_serving(config.socket_path):
        return outcome.DEFERRED, "the agent bridge is not serving"
    if config.grants.lookup(run.token) is None:
        return outcome.DEFERRED, "the run's bridge grant is gone from the grant book"
    return None


def capacity_park(task: Task, harness: Harness) -> TaskAttempt | None:
    if not in_control_plane():
        return None
    if not harness.capabilities.spawns_cli_child:
        return worker_lane_admission(task, seated=SlotSeats.seat_of(f"{TASK_OWNER}{task.pk}") is not None)
    if (problem := _grant_problem()) is not None:
        return settle_grant_loss(task, *problem)
    wake_grant_waits()
    run = RunScope.current()
    handed = HandedLogin.of_run(run.e2e_tenant, run.e2e_login) if run is not None else None
    exempt = not_applicable(task, run.e2e_exemption) if run is not None else None
    return exempt or refused_dispatch(task, handed) or capability_park(task) or refs_park(task)


def run_without_grant(task: Task, usage: AttemptUsage | None) -> TaskAttempt | None:
    run = RunScope.current()
    if not in_control_plane() or run is None:
        return None
    digest = token_hash(run.token)
    journal = RefusalJournal(BridgeConfig.from_env(os.environ).directory)
    if refused := journal.for_token(digest, run.started_at):
        reason = f"the bridge refused this run's {refused[0].kind} request: {refused[0].reason}"
        return settle_grant_loss(
            task, RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT, reason, token_hash=digest, usage=usage
        )
    checkouts = [Path(worktree.worktree_path) for worktree in task.ticket.worktrees.all() if worktree.worktree_path]
    if run.checkout_path is not None:
        checkouts.append(run.checkout_path)
    if not journal.without_token_under(checkouts, run.started_at):
        return None
    # A reported directory permits a bounded retry without attributing the request to this run.
    retries = (
        task.attempts.effective().filter(error__startswith=f"{LIMIT_PARKED_PREFIX}{TOKENLESS_RETRY_REASON}").count()
    )
    if retries >= GRANT_RETRIES:
        return None
    return park_dispatch(task, TOKENLESS_RETRY_REASON, seconds=RETRY_SECONDS, usage=usage)


def sandboxed_options(options: ClaudeAgentOptions) -> ClaudeAgentOptions:
    if not in_control_plane():
        return options
    sandboxed = replace(with_named_conversation(options), cli_path=SandboxPaths.launcher("claude-sandboxed"))
    run = RunScope.current()
    sandboxed.env = {**sandboxed.env, **seat_env(run.seat if run is not None else _held_seat.get())}
    if run is not None:
        if options.cwd is not None:
            run.checkout_path = Path(options.cwd).resolve()
            directory = run.bridge_directory or BridgeConfig.from_env(os.environ).directory
            grant_the_runs_places(GrantBook(directory / GRANTS_DIR_NAME), run.token, run.checkout_path)
        sandboxed.env = {
            **sandboxed.env,
            **_identity(run),
            **_e2e_login(run),
            **_e2e_tenant(run),
            **run.reads_env(READS_SETTING),
            **({NOT_HANDED_SETTING: ",".join(run.not_handed)} if run.not_handed else {}),
        }
        run.delivered_at = run.delivered_at or time.time()
    return sandboxed


def bridged_mcp(options: ClaudeAgentOptions) -> None:
    run = RunScope.current()
    servers = options.mcp_servers
    if not in_control_plane() or run is None or not isinstance(servers, dict) or TEATREE_MCP_SERVER_NAME not in servers:
        return
    bridged: McpStdioServerConfig = {
        "type": "stdio",
        "command": SandboxPaths.launcher("mcp-bridge"),
        "args": [],
        "env": _identity(run),
    }
    options.mcp_servers = {**servers, TEATREE_MCP_SERVER_NAME: bridged}
    run.delivered_at = run.delivered_at or time.time()


def _identity(run: RunScope) -> dict[str, str]:
    directory = run.bridge_directory or BridgeConfig.from_env(os.environ).directory
    identity = {RUN_TOKEN_SETTING: run.token, RUN_CONTEXT_SETTING: str(run.context_path)}
    return {**identity, BRIDGE_DIR_SETTING: str(directory)}


def _lease_seconds(limits: CaptureLimits) -> int:
    return int(limits.wait_seconds + (limits.run_seconds or 0) + LIFETIME_MARGIN_SECONDS)


def _e2e_login(run: RunScope) -> dict[str, str]:
    return {E2E_LOGIN_SETTING: run.e2e_login} if run.e2e_login else {}


def _e2e_tenant(run: RunScope) -> dict[str, str]:
    return {E2E_TENANT_SETTING: run.e2e_tenant} if run.e2e_tenant else {}


class SandboxRefusalError(RuntimeError):
    pass


def _no_seat(*_args: object, **_kwargs: object) -> tuple[int, str]:
    raise NoIdleSlotError.under(run_sockets_root(os.environ), because=NO_SEAT)


def isolated_shell(task_id: int | None) -> SlotShell | None:
    if not in_control_plane():
        return None
    seat = SlotSeats.seat_of(f"{TASK_OWNER}{task_id}") if task_id is not None else None
    return SlotShell(_no_seat if seat is None else partial(SlotSeats.capture_on, seat))


def isolation_refusal(phase: str | None) -> str | None:
    if not (in_control_plane() and phase):
        return None
    if not file_tools_confined():
        return NO_CONFINED_FILE_TOOLS
    # A coordinating run always has its place: the coordinator's own, or the run its claim was promised.
    available = is_coordinating(phase) or SlotSeats.has_room(SeatPool.of_phase(phase), kind=periodic_loop_kind(phase))
    return None if available else NO_ISOLATED_SLOT
