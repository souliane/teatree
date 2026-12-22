"""Django app config for ``teatree.agents`` — registration only, no SDK imports.

``ready()`` runs inside every ``django.setup()``, which is on the critical path of
EVERY ``t3`` invocation that touches the ORM — including ``t3 mcp serve``, whose
startup has to fit the MCP client's handshake window. Importing the runners here
eagerly pulled ``teatree.agents.runner`` -> ``teatree.agents.harness`` ->
``pydantic_ai.models.openai`` -> the whole ``openai.types.*`` pydantic model tree,
which can take seconds. A client that gives up
before that finishes reports only ``Connection closed``.

So the registries are handed THUNKS instead. Both are inversion seams
(:mod:`teatree.core.agent_runner`, :mod:`teatree.core.deterministic_phases`)
that store a callable and invoke it later, so the import moves from app-ready to
first dispatch — paid by the code path that actually needs a model client, and by
nothing else. The registries stay fail-loud: an unresolvable runner raises out of
the thunk exactly as it would have raised out of ``ready()``.
"""

import logging
from typing import TYPE_CHECKING

from django.apps import AppConfig

if TYPE_CHECKING:
    from teatree.core.models import Task, TaskAttempt, Ticket
    from teatree.core.models.ticket_wanted_record import WantedVerdict
    from teatree.core.models.types import SlackAnswerContext
    from teatree.types import SkillMetadata

logger = logging.getLogger(__name__)


def run_agent_deferred(task: "Task", *, phase: str, overlay_skill_metadata: "SkillMetadata") -> "TaskAttempt":
    """Dispatch to the real agent runner, importing the agent SDKs on first use."""
    from teatree.agents.runner import run_agent

    return run_agent(task, phase=phase, overlay_skill_metadata=overlay_skill_metadata)


def answers_to_own_pool_deferred(task: "Task") -> bool:
    from teatree.agents.credential_owner import answers_to_own_pool

    return answers_to_own_pool(task)


def paid_lane_open_deferred() -> bool:
    from teatree.agents.credential_policy import paid_lanes
    from teatree.config import get_effective_settings

    return bool(paid_lanes(get_effective_settings()))


def run_short_describe_deferred(task: "Task") -> str:
    """Dispatch to the real ``short_describe`` runner, importing it on first use."""
    from teatree.agents.ticket_short_description import run_short_describe

    return run_short_describe(task)


def decide_ticket_wanted_deferred(ticket: "Ticket") -> "WantedVerdict":
    """Dispatch to the pre-start ``ticket_wanted`` judge, importing the agent SDKs on first use."""
    from teatree.agents.ticket_wanted import decide

    return decide(ticket)


def observe_rule_deferred(site: str, *facts: object, **named: object) -> None:
    from teatree.agents.core_rule_sites import OBSERVERS
    from teatree.agents.decision import endpoint

    try:
        if endpoint() is not None:
            OBSERVERS[site](*facts, **named)
    except Exception:
        logger.exception("the decision model's record beside the %s rule failed; the rule's decision stands", site)


def coordinator_reply_problems_deferred(reply: str) -> list[str]:
    """The coordinator answer contract's problems with *reply*, for the admin post contract that cannot import it."""
    from teatree.agents.coordinator_answer_contract import check

    return check(reply)


def asked_by_a_colleague_deferred(context: "SlackAnswerContext") -> bool:
    from teatree.agents.colleague_run import asked_by_a_colleague

    return asked_by_a_colleague(context)


def run_evals_deferred(task: "Task") -> str:
    from teatree.agents.evals_phase import run_evals

    return run_evals(task)


class AgentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "teatree.agents"
    verbose_name = "TeaTree Agents"

    def ready(self) -> None:  # noqa: PLR6301 — Django AppConfig.ready() hook; on the class by Django contract, uses no self
        from teatree.agents.interrupted_work import hand_over_checkout_work
        from teatree.core.admission.runtime_hooks import hooks
        from teatree.core.agent_runner import register_agent_runner
        from teatree.core.deterministic_phases import register_phase_runner
        from teatree.core.modelkit.gate_registry import (
            ASKED_BY_COLLEAGUE,
            KEEP_CHECKOUT_WORK,
            REPLY_CHECK,
            RULE_DECIDED,
            register_resolver,
        )
        from teatree.core.modelkit.phases import EVALS_PHASE, SHORT_DESCRIBE_PHASE

        hooks.paid_lane = paid_lane_open_deferred
        hooks.own_pool_work = answers_to_own_pool_deferred
        register_agent_runner(run_agent_deferred)
        register_resolver("ticket_wanted", decide_ticket_wanted_deferred)
        register_resolver(KEEP_CHECKOUT_WORK, hand_over_checkout_work)
        register_resolver(REPLY_CHECK, coordinator_reply_problems_deferred)
        register_resolver(ASKED_BY_COLLEAGUE, asked_by_a_colleague_deferred)
        register_resolver(RULE_DECIDED, observe_rule_deferred)
        # short_describe is deterministic, not agentic — the agentic runner has
        # no path to Ticket.short_description at all, so it narrated a summary it never
        # wrote. Registered here (not imported by core) to keep the layer inversion.
        register_phase_runner(SHORT_DESCRIBE_PHASE, run_short_describe_deferred)
        register_phase_runner(EVALS_PHASE, run_evals_deferred)
