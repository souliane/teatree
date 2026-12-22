"""What a run cost and how it ran, stamped onto the ``TaskAttempt`` row that records it."""

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING, TypedDict

from teatree.agents.credential_owner import signer_owner
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.models.task_attempt import ROLLED_OVER_KEY
from teatree.utils.secrets import AccountPool

if TYPE_CHECKING:
    from teatree.agents.pydantic_ai_turn import ToolCallEntry
    from teatree.core.models import Task
    from teatree.llm.usage_tee import RequestRecord


@dataclasses.dataclass(frozen=True)
class AttemptUsage:
    """Usage stats stamped onto a recorded :class:`TaskAttempt`.

    All optional — a backend reports what it has. ``claude -p`` parses these
    from the CLI envelope; an in-session ``record-attempt`` may omit them.
    """

    agent_session_id: str = ""
    recording_source: str = ""
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None
    #: Whether ``cost_usd`` is the CLI session's running total, which a resumed session carries over from earlier runs.
    cost_is_session_total: bool = False
    num_turns: int | None = None
    context_tokens: int | None = None
    context_window_tokens: int | None = None
    model_fell_back: bool = False
    # The Layer-2 lane (``TaskAttempt.Lane``) this
    # attempt's credential authenticated through, or ``""`` when unattributed.
    lane: str = ""
    account: str = ""
    # Whether ``cost_usd`` is a price-table ESTIMATE (True) rather than a real
    # reported (CLI/SDK/metered-router) figure. Default True so a recorder path that does
    # not compute a reported cost is flagged conservatively as an estimate.
    cost_is_estimated: bool = True
    # Turns ran but the provider reported no spend — recorded as a positive
    # marker so the metered ledger can tell it from a park that billed nothing.
    usage_unknown: bool = False
    # Tier 3 dispatch provenance: the per-tier reasoning effort the spawn
    # resolved and the resolved skill-bundle names. Both empty on a recorder path
    # that has no dispatch context (e.g. an in-session record-attempt).
    reasoning_effort: str = ""
    skills_loaded: list[str] = dataclasses.field(default_factory=list)
    skill_assurance: Mapping[str, object] | None = None
    selected_harness: str = ""
    selected_provider: str = ""
    selected_model: str = ""
    route_candidate_index: int | None = None
    route_source_skill: str = ""
    fallback_reason: str = ""
    fallback_from_attempt_id: int | None = None
    # Tool calls the run emitted. ``None`` means UNMEASURED — the in-session
    # ``record-attempt`` path hands over a sub-agent's envelope and never saw its
    # tool stream — and is deliberately distinct from a measured ``0``, which is
    # the positive evidence that the run could not act
    # (:mod:`teatree.agents.action_verification`).
    tool_calls: int | None = None
    # The per-request usage records the run's transport measured (``teatree.llm.usage_tee``);
    # empty on a lane that measures none.
    usage_per_request: "list[RequestRecord]" = dataclasses.field(default_factory=list)
    # The run's tool-call trajectory (``pydantic_ai_turn.StreamedToolCapture``); empty when unmeasured.
    trajectory: "list[ToolCallEntry]" = dataclasses.field(default_factory=list)
    # The failure kinds the run settled with its own session before it ended, one entry per follow-up turn sent.
    in_session_refusals: tuple[str, ...] = ()
    # The session closed at its rollover bound: the next generation starts a fresh conversation.
    rolled_over: bool = False
    pool: AccountPool | None = None


class SpendColumns(TypedDict, total=False):
    """The ``TaskAttempt`` columns describing what a run cost. Absent = not recorded."""

    agent_session_id: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    num_turns: int | None
    context_tokens: int | None
    context_window_tokens: int | None
    model_fell_back: bool
    lane: str
    account: str
    account_owner: str
    account_kind: str
    cost_is_estimated: bool
    usage_unknown: bool
    reasoning_effort: str
    skills_loaded: list[str]
    selected_harness: str
    selected_provider: str
    selected_model: str
    route_candidate_index: int | None
    route_source_skill: str
    fallback_reason: str
    fallback_from_attempt_id: int | None


#: The key of the attempt's result that keeps the session total its run reported, beside the cost it adds to it.
SESSION_TOTAL_KEY = "session_total_cost_usd"


def own_cost_usd(usage: AttemptUsage) -> float | None:
    """What this run spent: the session total it reported, less the total the session had reached before it.

    A row recorded before the total was kept beside the cost is itself a session total, which is what it recorded.
    """
    reported = usage.cost_usd
    if reported is None or not usage.cost_is_session_total or not usage.agent_session_id:
        return reported
    from teatree.core.models import TaskAttempt

    earlier = (
        TaskAttempt.objects.filter(agent_session_id=usage.agent_session_id, cost_usd__isnull=False)
        .order_by("-pk")
        .first()
    )
    if earlier is None or earlier.cost_usd is None:
        return reported
    kept = earlier.result.get(SESSION_TOTAL_KEY) if isinstance(earlier.result, dict) else None
    before = float(kept) if isinstance(kept, int | float) and not isinstance(kept, bool) else earlier.cost_usd
    return reported - before if reported >= before else reported


def usage_fields(
    usage: AttemptUsage | None, *, task: "Task | None" = None, pool: AccountPool | None = None
) -> SpendColumns:
    """The ``TaskAttempt`` spend columns for *usage* — or NONE of them when there is none.

    One mapping the success and failure recorders share, because they diverged: only the
    success path wrote spend, so every post-turn failure (a lost lease, an evidence-gate
    refusal, a harness crash) discarded tokens already billed.

    ``None`` leaves the spend columns NULL and preserves the personal owner. The
    distinction: a pre-turn park never spent, and a zero there would be a WORSE lie than a
    NULL because a zero reads as a measurement.
    """
    pool = pool or (usage.pool if usage is not None else None)
    owner = pool.owner if pool is not None else signer_owner(task, None) if task is not None else ""
    kind = pool.kind if pool is not None else ""
    if usage is None:
        return SpendColumns(account_owner=owner, account_kind=kind) if owner else SpendColumns()
    return SpendColumns(
        agent_session_id=usage.agent_session_id,
        model=usage.model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cost_usd=own_cost_usd(usage),
        num_turns=usage.num_turns,
        context_tokens=usage.context_tokens,
        context_window_tokens=usage.context_window_tokens,
        model_fell_back=usage.model_fell_back,
        lane=usage.lane,
        account=usage.account,
        account_owner=owner,
        account_kind=kind,
        cost_is_estimated=usage.cost_is_estimated,
        usage_unknown=usage.usage_unknown,
        reasoning_effort=usage.reasoning_effort,
        skills_loaded=list(usage.skills_loaded),
        selected_harness=usage.selected_harness,
        selected_provider=usage.selected_provider,
        selected_model=usage.selected_model,
        route_candidate_index=usage.route_candidate_index,
        route_source_skill=usage.route_source_skill,
        fallback_reason=usage.fallback_reason,
        fallback_from_attempt_id=usage.fallback_from_attempt_id,
    )


def with_transport_records(result: AgentResultBlob | None, usage: AttemptUsage | None) -> AgentResultBlob:
    """*result* plus the per-request usage and tool trajectory the run measured — beside the envelope, never in it."""
    blob: AgentResultBlob = dict(result or {})
    # Every recorder path (success, salvage, lease loss, pre-run refusal) lands
    # through here. Never persist agent-supplied application references; the
    # bounded assurance receipt stores only a declaration marker.
    blob.pop("skill_application", None)
    if usage is not None and usage.recording_source:
        blob["recording_source"] = usage.recording_source
    if usage is not None and usage.cost_is_session_total and usage.cost_usd is not None:
        blob[SESSION_TOTAL_KEY] = usage.cost_usd
    if usage is not None and usage.usage_per_request:
        blob["usage_per_request"] = list(usage.usage_per_request)
    if usage is not None and usage.trajectory:
        blob["tool_calls"] = list(usage.trajectory)
    if usage is not None and usage.in_session_refusals:
        blob["in_session_refusals"] = list(usage.in_session_refusals)
    if usage is not None and usage.rolled_over:
        blob[ROLLED_OVER_KEY] = True
    if usage is not None and usage.skill_assurance is not None:
        blob["skill_assurance"] = dict(usage.skill_assurance)
    return blob
