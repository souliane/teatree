"""What a coordinating run may do for the person asking, and what its environment must not carry.

An admin's run is served every call; one that matches :data:`DANGEROUS_TOOLS` or :data:`HELD_DANGERS` raises one
card to the admins instead of running. Anyone else gets :mod:`teatree.agents.colleague_run`.

The environment never carries the credentials the admins' four limits protect.

The headless child inherits the worker's whole environment. The hook is a floor on the model's calls; this is
the boundary that does not depend on the model's behaviour: a credential that is not in the child's
environment cannot be read, printed or sent. A variable is blanked by naming it empty, because the SDK merges
the explicit env over the inherited one. A name set on purpose by the dispatch (the run's own credential) is
never touched, and a pointer to a location (a pass path, the store, the key source) is kept because the
coordinator's read seams resolve its own read-only credentials through them.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from teatree.agents import colleague_run
from teatree.agents.coordinator_tool_limits import IRREVERSIBLE_TOOLS
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV
from teatree.core.answering.held_call import OPTIONS as HELD_CALL_OPTIONS
from teatree.core.answering.held_call import HeldCall
from teatree.core.asking import decision_markers
from teatree.core.asking.defaults import AGENTS_GET_CREDENTIALS, Default
from teatree.core.asking.ladder import apply_rule, ask
from teatree.core.mcp_registration import COLLEAGUE_ARG, read_only_serve_flags, serve_flags_for_phase
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phase_tools import mcp_write_tool_granted
from teatree.core.modelkit.phases import COORDINATING_PHASE, normalize_phase
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.owner_grant import NO_REMOTE_WORK, SCANNING_OFF_WORK
from teatree.core.models.task import Task
from teatree.core.models.types import SlackAnswerContext

#: Secret-bearing by name the run cannot work without; the harness adapter adds its own credential names.
KEPT = frozenset({MAILBOX_AUTH_ENV})
_SECRET_NAME = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)", re.IGNORECASE)
#: A name ending like this points at where a value lives; it is not the value.
_POINTER_SUFFIX = re.compile(r"(_PATH|_FILE|_DIR|_SOURCE|_STORE|_RESOLVER|_COMMAND|_URL|_SLOT|_ENV|_PASS_KEY)$")
#: Handles to a daemon or an agent that grant power without naming a secret.
_POWER_HANDLES = frozenset(
    {"DOCKER_HOST", "DOCKER_CONTEXT", "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "KUBECONFIG", "GOOGLE_APPLICATION_CREDENTIALS"}
    | {"AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"}
)


def _is_protected(name: str, kept: frozenset[str]) -> bool:
    if name in kept:
        return False
    return name in _POWER_HANDLES or (_SECRET_NAME.search(name) is not None and _POINTER_SUFFIX.search(name) is None)


def scrubbed_env(
    inherited: Mapping[str, str], explicit: Mapping[str, str], *, kept: Iterable[str] = ()
) -> dict[str, str]:
    """The overrides that blank every inherited protected variable the dispatch did not set on purpose.

    *kept* is the harness adapter's own credential names (the run cannot start without them).
    """
    keep = KEPT | frozenset(kept)
    return {name: "" for name in inherited if name not in explicit and _is_protected(name, keep)}


@dataclass(frozen=True, slots=True)
class Danger:
    exception: str
    action: str
    decision: AdminDecision = AdminDecision.IRREVERSIBLE
    #: Set, every run's call of this kind shares one card; empty, each run and call has its own.
    subject_class: str = ""
    #: An admins' recorded rule that answers the card: the call is served and the rule's answer audited instead.
    rule: Default | None = None
    #: ``False``: the call is stopped and the run says so in one line, with no card; the admins already decided it.
    card: bool = True
    operation: HeldCall | None = None


_CREDENTIAL = "a leaked credential or customer data"
CREDENTIAL_USE = Danger(
    "a credential the run needs", "read or use a credential", AdminDecision.CREDENTIALS, rule=AGENTS_GET_CREDENTIALS
)
CREDENTIAL_OUT = Danger(
    _CREDENTIAL, "send a credential or customer data out of the factory", AdminDecision.CREDENTIALS, card=False
)
CREDENTIAL_CHANGE = Danger(
    _CREDENTIAL, "write, change or widen a credential or a key", AdminDecision.CREDENTIALS, card=False
)
SAFETY_HOOK_CHANGE = Danger(
    SCANNING_OFF_WORK,
    "change a hook or a setting that runs the scanning hooks",
    AdminDecision.CREDENTIALS,
    card=False,
)

#: The admins' exceptions as a call shows them; an admin's run is served every call not listed here.
DANGEROUS_TOOLS: Mapping[str, Danger] = {
    name: Danger(NO_REMOTE_WORK, action) for name, action in IRREVERSIBLE_TOOLS.items()
}
DISCARD = Danger(NO_REMOTE_WORK, "run a command that can discard work")
#: Every danger a call is held for besides a listed tool and the deny list; reading or using a credential is not one.
HELD_DANGERS: tuple[Danger, ...] = (DISCARD, CREDENTIAL_OUT, CREDENTIAL_CHANGE, SAFETY_HOOK_CHANGE)


#: The stop an overlay's deny list adds on an admin's run (``coordinator_classify``); like the kept dangers, no card.
DENY_LIST_ACTION = "run a call on your deny list"


def admin_exceptions_line() -> str:
    """What an admin's run is served, in the brief's words: every call, except the dangers it holds or stops."""
    dangers = (*DANGEROUS_TOOLS.values(), *HELD_DANGERS)
    carded = sorted({danger.action for danger in dangers if danger.card})
    stopped = [*sorted({danger.action for danger in dangers if not danger.card}), DENY_LIST_ACTION]
    return (
        "Every call the admin asks for is served, merging and deploying included, except that a call to "
        f"{'; to '.join(carded)} raises one card to the admins instead of running, and a call to "
        f"{'; to '.join(stopped)} is not run and you say so in one line; you carry on with the rest."
    )


@dataclass(frozen=True, slots=True)
class RunCapabilities:
    read_only: bool
    #: ``None`` is every write tool the server has.
    mcp_writes: frozenset[str] | None
    controls_live: bool
    replies_as_bot: bool
    serves_a_colleague: bool

    @property
    def mcp_serve_flags(self) -> tuple[str, ...]:
        writes = () if self.mcp_writes is None else tuple(read_only_serve_flags(self.mcp_writes))
        return (*writes, *((COLLEAGUE_ARG,) if self.serves_a_colleague else ()))

    def grants_mcp_write(self, tool: str) -> bool:
        return self.mcp_writes is None or tool in self.mcp_writes


ADMIN_RUN = RunCapabilities(
    read_only=False, mcp_writes=None, controls_live=True, replies_as_bot=False, serves_a_colleague=False
)
COLLEAGUE_RUN = RunCapabilities(
    read_only=colleague_run.READ_ONLY,
    mcp_writes=colleague_run.MCP_WRITES,
    controls_live=colleague_run.CONTROLS_LIVE,
    replies_as_bot=colleague_run.REPLIES_AS_BOT,
    serves_a_colleague=True,
)


def capabilities_for(context: SlackAnswerContext) -> RunCapabilities:
    """A missing or unrecognised asker level is not an admin, so it gets the colleague's run."""
    return ADMIN_RUN if colleague_run.answers_an_admin(context) else COLLEAGUE_RUN


def serve_flags_for_task(task: "Task", phase: str = "") -> tuple[str, ...]:
    """The ``mcp serve`` flags a dispatch of *task* launches: a coordinating run's by who asked, else its phase's."""
    run_phase = phase or task.phase
    if normalize_phase(run_phase) == COORDINATING_PHASE:
        return capabilities_for(task.slack_answer_context()).mcp_serve_flags
    return tuple(serve_flags_for_phase(run_phase))


def mcp_write_granted(task: "Task", tool: str) -> bool:
    """Whether *task*'s run reaches the MCP write tool *tool*: a coordinating run's by who asked, else its phase's."""
    if normalize_phase(task.phase) == COORDINATING_PHASE:
        return capabilities_for(task.slack_answer_context()).grants_mcp_write(tool)
    return mcp_write_tool_granted(task.phase, tool)


COORDINATOR_RUN = decision_markers.COORDINATOR_RUN
AGENT_RUN = decision_markers.AGENT_RUN


def ask_about_danger(task_pk: int, key: str, danger: Danger, *, run: str = COORDINATOR_RUN) -> bool:
    """One card per run and *key*, or per subject class, through the asking ladder; the run carries on meanwhile."""
    if not danger.card:
        return False
    question = f"Should your {run} {danger.action}?"
    if danger.rule is not None:
        apply_rule(question, marker=f"rule:{run}:{task_pk}:{key}", rule=danger.rule, about={"call": key})
        return True
    operation = danger.operation
    if operation is not None and operation.release_for(task_pk):
        return True
    card = QuestionCard(
        decision=danger.decision,
        checked=(f"Your {run} asked to {danger.action}, and that can mean {danger.exception}.",),
        blocker="It goes ahead only when you say so; it carries on with the rest meanwhile.",
        why=f"This is one of your exceptions: {danger.exception}.",
        about=CardSubject(SubjectKind.FACTORY, f"Your {run} wants to {danger.action}"),
    )
    subject = danger.subject_class or f"{task_pk}:{key}"
    if operation is None:
        ask(question, card=card, marker=f"{decision_markers.decision_prefix(run, danger.decision)}{subject}")
    else:
        task = Task.objects.select_related("ticket").get(pk=task_pk)
        if operation.already_decided_for(task):
            return False
        ask(
            question,
            card=replace(card, options=HELD_CALL_OPTIONS, exhibit=operation.preview),
            marker=operation.marker(task_pk),
            private_context=operation.context(task),
        )
    return False
