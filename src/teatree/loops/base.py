"""MiniLoop dataclass — the per-domain unit the loop-table fan-out dispatches.

A :class:`MiniLoop` is a typed contract every domain package exposes via a
module-level ``MINI_LOOP: MiniLoop`` constant. The loop-table fan-out discovers
these constants via :func:`teatree.loops.registry.iter_loops` and fans out
the unified-verdict-admitted subset on each loop's DB-configured cadence

The ``build_jobs`` callable returns the list of :class:`_ScannerJob`
records (the :mod:`teatree.loop.job_identity` shape) that the fan-out hands
off to the existing :func:`teatree.loop.dispatch.dispatch` pipeline. This
preserves wire compatibility — the loop's plumbing under the fan-out is
unchanged, only the per-domain *grouping* of scan units is new.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict

from teatree.core.connector_keys import Connector
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_DUTIES

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
    from teatree.loop.job_identity import _ScannerJob
    from teatree.loop.scanners.notion_view import NotionLike


class LoopReach(StrEnum):
    """How far outside this box one loop's tick reaches. Declaration order is render order.

    ``COLLEAGUE`` is a REFINEMENT of ``EGRESS``, not a peer: reaching a person is
    a way of acting outward, so :attr:`MiniLoop.reach` folds ``EGRESS`` in for any
    loop declaring ``COLLEAGUE``. Filtering on ``egress`` therefore catches every
    colleague-reaching loop, while ``colleague`` narrows to the ones whose action
    lands in a human's attention — a Slack post, a DM, a reaction on someone's
    message — where being wrong costs far more than a mis-set label on the forge.
    """

    INGRESS = "ingress"
    EGRESS = "egress"
    COLLEAGUE = "colleague"


class LoopDeterminism(StrEnum):
    """Whether a loop's tick can call a model.

    ``DETERMINISTIC`` is pure code: no model call, no spend, no nondeterminism.
    ``AI`` is any path that dispatches an agent or otherwise calls a model — one
    such path anywhere in the tick is enough, because the tag's whole value is
    telling the owner which loops can never surprise them.
    """

    DETERMINISTIC = "deterministic"
    AI = "ai"


class BuildJobsContext(TypedDict, total=False):
    """The per-tick context the loop-table fan-out spreads into ``build_jobs``.

    Mirrors :class:`teatree.loop.tick.TickRequest`'s fields. ``total=False``
    because each mini-loop's ``build_jobs`` accepts only the subset of
    keys it needs (the rest are swallowed by its ``**_`` catch-all), and
    the live tick's single-overlay path omits ``backends``.
    """

    backends: "list[OverlayBackends] | None"
    host: "CodeHostBackend | None"
    messaging: "MessagingBackend | None"
    notion_client: "NotionLike | None"
    ready_labels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MiniLoop:
    """One per-domain unit the loop-table fan-out dispatches per tick.

    ``name`` is the durable identity used to match this mini-loop to its DB
    ``Loop`` row — must match the package directory name under
    ``src/teatree/loops/``.

    ``default_cadence_seconds`` is NOT the live cadence and is not what a fresh
    install seeds. Cadence is stored in ONE place — the ``[loops.<name>]`` table of
    ``config/defaults.toml``, which seeds the DB ``Loop`` row's ``delay_seconds`` /
    ``daily_at``, and that row is the single source the loop-table fan-out
    field: they routinely disagree (``arch_review`` and ``news`` declare 3600 here
    while the shipped row is a daily ``daily_at``), and only the row is live. The one
    thing this field still decides is the ``cadence_is_floor`` ceiling below
    (``loop_cadence_editing._registry_floor_seconds``) — a non-floor loop's value is
    inert, so a second storage of a value nothing reads is what this seam still owes.

    ``build_jobs`` returns the list of scanner jobs the loop-table fan-out will
    dispatch via the existing :mod:`teatree.loop.dispatch` pipeline. Signature is
    ``**kwargs`` so build callables can accept whichever subset of the per-tick
    context (backends, host, messaging, notion_client, ready_labels) they need.

    ``periodic_phases`` names the task phases of a task-producing periodic loop, one per
    duty, ``()`` for every other loop. The tick then requires its scanners to queue and hand
    over a task or emit a named reason, records ``loop-silent:<loop>`` health when they do
    neither, and releases the cadence claim only for a retryable hold or a silent scanner.

    ``cadence_is_floor`` marks a loop that gates its own work internally (its
    scanner carries a private cadence or a marker) and whose outer cadence is
    therefore a FLOOR — the fastest sane outer tick, set so the inner cadence
    still fires on time. Slowing such a loop past ``default_cadence_seconds``
    silently starves the inner cadence, so the cadence editor
    (:mod:`teatree.loops.loop_cadence_editing`) treats it as a hard ceiling on
    the interval and refuses a once-a-day wall-clock time.

    ``off_live_tick`` excludes the loop from the live work loop's scanner fan-out
    loop-timer chains — it is driven by its own ``off_tick_command`` instead, gating on
    the same ``Loop.is_due`` / ``last_run_at`` ledger. Reserved for the heavy passes
    (``dream``, ``directive_loop``) that must not run on or re-arm the
    live tick. Default ``False`` → every existing loop is unchanged.

    ``off_tick_command`` is the management-command argv tail
    (:func:`teatree.loops.off_live_tick_driver.drive_off_live_tick_loops` runs
    ``python -m teatree <off_tick_command>``) that drives an ``off_live_tick`` loop.
    It is what makes such a loop reachable at all: with the live fan-out and the timer
    chains both excluding it, a loop that declares no command has NO driver — the state
    :func:`teatree.loops.loop_staleness.driverless_loops` alarms on. Meaningless on a
    live-tick loop, which the timer chain already drives.

    ``off_tick_deadline_seconds`` is the per-loop ceiling
    :func:`teatree.loops.off_live_tick_driver.drive_off_live_tick_loops` enforces on that
    subprocess, ``None`` ⇒ the driver's shared default. It exists because a shared
    deadline cannot be right for every off-live-tick loop at once: ``dream`` carries an
    IN-PASS wall-clock budget and needs the external SIGKILL to sit above it, or the kill
    lands first and the pass never reaches its own tail. Meaningless on a live-tick loop,
    whose deadline the timer chain computes from its cadence.

    ``status_detail`` is a read-only one-line account of what the loop is working through
    (``t3 loops list`` shows it beside the row), for a loop whose backlog is not a ledger row.

    ``connectors`` names the services the loop's jobs use; its tick checks only those, plus the model when it is an
    ``ai`` loop (:attr:`uses`), so a connector it never touches can neither be down for it nor missing.

    ``declared_reach`` and ``determinism`` are the loop's visible tags, and they live
    HERE rather than on the mutable ``Loop`` DB row so no surface can render a
    classification that disagrees with what the code does. Both default to ``None``
    rejects — which keeps an empty ``declared_reach`` available as the real answer
    for a loop touching only this box's own state. Read :attr:`reach`, never
    ``declared_reach``: the property applies the colleague⇒egress implication.
    """

    name: str
    default_cadence_seconds: int
    build_jobs: Callable[..., list["_ScannerJob"]]
    periodic_phases: tuple[str, ...] = ()
    off_live_tick: bool = False
    cadence_is_floor: bool = False
    off_tick_command: tuple[str, ...] = ()
    off_tick_deadline_seconds: float | None = None
    declared_reach: frozenset[LoopReach] | None = None
    determinism: LoopDeterminism | None = None
    connectors: frozenset[Connector] | None = None
    status_detail: Callable[[], str] | None = None

    def __post_init__(self) -> None:
        if duty := LOOP_RUN_DUTIES.get(self.name):
            object.__setattr__(self, "periodic_phases", duty.phases)

    @property
    def uses(self) -> frozenset[Connector]:
        model = {Connector.MODEL} if self.determinism is LoopDeterminism.AI else set()
        return (self.connectors or frozenset()) | model

    @property
    def reach(self) -> frozenset[LoopReach]:
        declared = self.declared_reach or frozenset()
        if LoopReach.COLLEAGUE in declared:
            return declared | {LoopReach.EGRESS}
        return declared

    @property
    def tags(self) -> tuple[str, ...]:
        reached = tuple(member.value for member in LoopReach if member in self.reach)
        if self.determinism is None:
            return reached
        return (*reached, self.determinism.value)
