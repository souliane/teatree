"""The workflows a deploy must leave working, each judged from this box's live configuration, with no model call.

Red means set up and broken, and never holds a release back: init's verify stage puts each release's red rows on one
admin card and in one admin-channel alert. A workflow this box has not set up at all is only a warning, and so is one
whose every loop the operator holds on purpose (a preset, an override, a hold or ``FACTORY_DISABLED_LOOPS``): its row
records the hold, and no card asks about it. A loop held while another of its workflow runs is recorded, never excused.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO

from django.db import DatabaseError

from teatree.boot.boot_model_lane import NO_MODEL_LOGIN, role_mounts_model_logins
from teatree.box_probe.box_probe_rows import Row, State
from teatree.box_probe.on_behalf_probe import on_behalf_verdict
from teatree.box_probe.owner_message_filing_probe import owner_message_filing_verdict
from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.core.asking.decision_markers import CRITICAL_WORKFLOW_PREFIX as CARD_PREFIX
from teatree.core.asking.ladder import ask
from teatree.core.backend_factory import OwnerMessagingTransport, configured_messaging_from_overlay
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Loop
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.notify_targets import admin_card_channel
from teatree.credential_config import TokenKind
from teatree.credential_inventory import CredentialState, effective_instance_credentials, instance_ai_credentials
from teatree.loop.loop_state_db import ControlPlanesUnreadableError
from teatree.loops.enable_verdict import EnablePlanes
from teatree.owner_asks.owner_ask_settings import COORDINATOR_WATCH_ENABLED, coordinator_watch_enabled
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)

type Verdict = tuple[State, str]

CHECK_PREFIX = "critical:"
BROKEN_LINE = "factory-init: WARN step=critical-workflows {check}: {detail}"
ALERT_SIGNAL = "critical-workflow-broken"
_CARD_QUESTION = "A release started with a broken workflow: what should the factory do?"
_SEVERITY = (State.OK, State.WARN, State.RED)
#: Loop table keys, pinned to the registered mini-loops by the module's test.
REVIEW, SHIP, INBOX, INTAKE, FOLLOWUP = "review", "ship", "inbox", "issue_implementer", "followup"


@dataclass(frozen=True, slots=True)
class LoopSwitches:
    registered: frozenset[str]
    planes: EnablePlanes

    @classmethod
    def read(cls) -> "LoopSwitches":
        return cls(frozenset(Loop.objects.values_list("name", flat=True)), EnablePlanes.resolve())

    def held(self, loops: tuple[str, ...]) -> list[str]:
        return [loop for loop in loops if loop in self.registered and not self.planes.admits(loop)]

    def verdict(self, loops: tuple[str, ...]) -> Verdict:
        """Red for a loop the box lacks; a warning for one the operator holds."""
        if missing := [loop for loop in loops if loop not in self.registered]:
            return State.RED, f"no {', '.join(missing)} loop is registered; the next release's init seeds it"
        if held := self.held(loops):
            return State.WARN, "held on purpose: " + "; ".join(
                f"{loop} is {self.planes.refusal(loop)}" for loop in held
            )
        return State.OK, f"loops on: {', '.join(loops)}" if loops else "needs no loop"


@dataclass(frozen=True, slots=True)
class CriticalWorkflow:
    id: str
    name: str
    loops: tuple[str, ...] = ()
    config: Callable[[], Verdict] | None = None

    def row(self, switches: LoopSwitches) -> Row:
        verdicts = [switches.verdict(self.loops)]
        if self.config is not None:
            try:
                verdicts.append(self.config())
            except Exception as crash:
                logger.exception("the %s check crashed", self.id)
                verdicts.append((State.RED, f"its check could not run ({type(crash).__name__})"))
        # A workflow whose every loop the operator holds does not run, so nothing in it can be broken now.
        stopped = bool(self.loops) and len(switches.held(self.loops)) == len(self.loops)
        worst = State.WARN if stopped else max((state for state, _detail in verdicts), key=_SEVERITY.index)
        return Row(f"{CHECK_PREFIX}{self.id}", worst, f"{self.name}: {'; '.join(detail for _s, detail in verdicts)}")


def coordinator_watch_verdict() -> Verdict:
    if not coordinator_watch_enabled():
        return State.RED, f"{COORDINATOR_WATCH_ENABLED} is false, so the coordinator watch does not run"
    return State.OK, "the coordinator watch is switched on"


def owner_cards_verdict() -> Verdict:
    if configured_messaging_from_overlay(FACTORY_OVERLAY) is None:
        if not OwnerMessagingTransport.chat_is_set_up():
            return State.OK, "no chat is set up, so each card waits on the dashboard"
        return State.WARN, "no Slack connection on this box, so no card is sent"
    if not admin_card_channel():
        return State.RED, "Slack is connected but no admin card channel is set, so every card waits unposted"
    return State.OK, "cards go to the admin card channel"


#: What the subscription lane and the API key lane, each holding a credential or not, say about failing over.
_LANES_HELD: dict[tuple[bool, bool], Verdict] = {
    (True, True): (State.OK, "a subscription and an API key credential are held"),
    (True, False): (State.RED, "the API key lane holds no credential, so a run cannot fail over to it"),
    (False, True): (State.OK, "no subscription login is stored, so every run uses the API key"),
    (False, False): (State.WARN, "no model credential is mounted yet"),
}


def model_failover_verdict() -> Verdict:
    provider = get_effective_settings(FACTORY_OVERLAY).agent_harness_provider
    if provider is not AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY:
        return State.WARN, f"no failover configured (agent_harness_provider is {provider or 'unset'})"
    if not role_mounts_model_logins():
        return State.WARN, f"{NO_MODEL_LOGIN}, so the lanes are not counted"
    try:
        oauth, keys = _read_failover_lanes()
    except SecretStoreError:
        return State.RED, "an instance model credential could not be read"
    return _LANES_HELD[bool(oauth), bool(keys)]


def _read_failover_lanes() -> tuple[int, int]:
    credentials = effective_instance_credentials(instance_ai_credentials(fresh=True))
    if any(item.state is CredentialState.UNREADABLE for item in credentials):
        message = "an instance model credential could not be read"
        raise SecretStoreError(message)
    return (
        sum(item.usable and item.kind is TokenKind.OAUTH for item in credentials),
        sum(item.usable and item.kind is TokenKind.API_KEY for item in credentials),
    )


CRITICAL_WORKFLOWS: tuple[CriticalWorkflow, ...] = (
    CriticalWorkflow("on-behalf", "posting and approving in an admin's name", (REVIEW, SHIP), on_behalf_verdict),
    CriticalWorkflow("owner-cards", "owner cards reach Slack and answers resume work", (INBOX,), owner_cards_verdict),
    CriticalWorkflow("intake", "assigned tickets are taken in", (INTAKE,)),
    CriticalWorkflow("review-requests", "review requests and reminders", (REVIEW, FOLLOWUP)),
    CriticalWorkflow("gitlab-events", "GitLab events wake the ship loop", (INBOX, SHIP)),
    CriticalWorkflow("model-failover", "a spent subscription fails over to the API key", (), model_failover_verdict),
    CriticalWorkflow("coordinator-watch", "the coordinator watch runs", (FOLLOWUP,), coordinator_watch_verdict),
    CriticalWorkflow(
        "owner-message-filing", "an admin's new message is filed as an ask", (FOLLOWUP,), owner_message_filing_verdict
    ),
)


def critical_workflow_rows() -> list[Row]:
    try:
        switches = LoopSwitches.read()
    except (DatabaseError, ControlPlanesUnreadableError) as unread:
        return [Row(f"{CHECK_PREFIX}loops", State.RED, f"the loop tables could not be read ({type(unread).__name__})")]
    return [workflow.row(switches) for workflow in CRITICAL_WORKFLOWS]


def _ask_the_admins(release: str, causes: str) -> None:
    marker = f"{CARD_PREFIX}{release}"
    if DeferredQuestion.objects.filter(dedupe_marker=marker).exists():
        return
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The check of the live settings found a critical workflow set up and broken.",),
        blocker="Only an admin can say whether the cause is fixed in place or the release is taken back.",
        why="A broken workflow never holds a release back, so the factory tells you here and goes on.",
        about=CardSubject.factory("The critical workflows of this release"),
        if_unanswered="The release keeps running, and the workflow stays broken until its cause is fixed.",
    )
    # Posted as written: the card composer may drop a card that offers no choice.
    ask(_CARD_QUESTION, card=card.with_quote(_CARD_QUESTION, causes), marker=marker, composed=True)


def alert_broken_workflows(err: IO[str], *, release: str) -> None:
    """Print every row; a release with a red one gets one admin card and one admin-channel alert, never a refusal."""
    rows = critical_workflow_rows()
    for row in rows:
        err.write(f"factory-init: {row.render()}\n")
    broken = [row for row in rows if row.state is State.RED]
    for row in broken:
        err.write(BROKEN_LINE.format(check=row.check, detail=row.detail) + "\n")
    # Only init names a release; a run by hand prints its rows and tells nobody.
    if not (broken and release):
        return
    causes = " / ".join(row.detail for row in broken)
    try:
        _ask_the_admins(release, causes)
    finally:
        # The alert goes out even when the card cannot be recorded.
        notify_user(
            f"A release started with a broken critical workflow. {causes}",
            kind=NotifyKind.INFO,
            idempotency_key=f"{ALERT_SIGNAL}:{release}",
            audience=NotifyAudience.ADMIN_ESCALATION,
            linkify=False,
            factory_wide=True,
        )
