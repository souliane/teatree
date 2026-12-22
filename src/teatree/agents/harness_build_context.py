"""The context a harness factory builds from, and what a spec reads from it when it declares nothing."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER

if TYPE_CHECKING:
    from teatree.config.agent_spawn import AgentConfig
    from teatree.config.settings import UserSettings
    from teatree.core.models import Task


@dataclass(frozen=True, slots=True)
class HarnessBuildContext:
    """The resolution context a harness factory builds an instance from.

    *task* is the dispatch about to run (a resumable backend rehydrates its parked
    thread from it); *phase* opts a dispatch into a phase-scoped tool layer; *settings*
    is the resolved effective settings a factory reads its per-backend knobs from
    (router lane, credentials, request cap). A factory is free to ignore any of them —
    the ``claude_sdk`` factory needs none. A *preview* selection records no route observation.
    """

    task: "Task | None" = None
    phase: str | None = None
    settings: "UserSettings | None" = None
    overlay: str = ""
    model: str = ""
    tier: str | None = None
    provider: str = ""
    account_owner: str = INSTANCE_ACCOUNT_OWNER
    agent_config: "AgentConfig | None" = None
    preview: bool = False


def always_available(context: HarnessBuildContext) -> str | None:
    del context
    return None


def requested_model(context: HarnessBuildContext) -> str:
    return context.model
