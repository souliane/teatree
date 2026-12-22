"""The owner's messages, asks in each state and the owner's proof, for the owner-ask store and command tests."""

import datetime as dt
import json
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from itertools import count
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core import notify as notify_module
from teatree.core.models import ConfigSetting, Ticket
from teatree.core.models.approval_policy import COORDINATOR_WATCH_RECORD, OWNER_MESSAGE_FILING
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import Evidence, OwnerAsk
from teatree.ops.models.owner_ask_confirmation import accept_version
from teatree.ops.models.owner_ask_message import Origin, OwnerAskMessage
from teatree.ops.models.owner_ask_values import Obligation
from teatree.ops.models.owner_ask_vocabulary import Actor, AskSource, AskState, RefKind, VersionKind
from teatree.ops.models.owner_proof import OwnerProof, ProofKind
from teatree.owner_asks.obligations import raise_obligation
from teatree.owner_asks.owner_ask_pointer import digest, fingerprint_of, short_digest
from teatree.owner_asks.owner_ask_settings import LOOP_ENABLED
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._label_events_kit import registry

OWNER_SLACK_ID = "U0OWNER"
AGENT_SLACK_ID = "U0AGENT"
ONE_CHANGELOG_REQUEST = "Keep one changelog for all changes, not one file per change."
_KEYS = count(1)


def asks(*args: str) -> tuple[int, str]:
    out = StringIO()
    code = 0
    try:
        call_command("asks", *args, stdout=out)
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    return code, out.getvalue()


def status_json() -> dict:
    return json.loads(asks("status", "--json")[1])


def tick() -> str:
    return asks("tick")[1]


def register_owner() -> Operator:
    registry()
    return Operator.objects.admins().get()


@contextmanager
def core_agrees_on_the_owner() -> Iterator[None]:
    with patch("teatree.ops.models.owner_proof.resolve_user_id", return_value=OWNER_SLACK_ID):
        yield


def switch_loop(*, on: bool) -> None:
    ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: on}})


def owner_said_yes(*action_classes: str) -> None:
    for action_class in action_classes:
        call_command("approval_dial", "set", action_class, "auto", stdout=StringIO())


class PostedCardThread:
    """A card posted to the owner, whose thread replies a stand-in Slack backend records."""

    TS = "1800000000.000001"

    def __init__(self, test: TestCase, card: DeferredQuestion) -> None:
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel="D0OWNER", slack_ts=self.TS)
        card.refresh_from_db()
        self.backend = MagicMock()
        self.backend.post_message.return_value = {"ok": True, "ts": "1800000000.000099"}
        self.backend.get_permalink.return_value = "https://example.slack.com/archives/D0OWNER/p1800000000000099"
        test.enterContext(patch.object(notify_module, "messaging_from_overlay", return_value=self.backend))
        test.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        test.enterContext(patch.object(notify_module, "resolve_user_id", return_value=OWNER_SLACK_ID))

    def said(self) -> str:
        return " ".join(
            call.kwargs["text"]
            for call in self.backend.post_message.call_args_list
            if call.kwargs.get("thread_ts") == self.TS
        )


class OwnerWithTheLoopOnTestCase(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=True)
        owner_said_yes(OWNER_MESSAGE_FILING, COORDINATOR_WATCH_RECORD)


def owner_proof(
    ref: str = "m1",
    *,
    slack_id: str = OWNER_SLACK_ID,
    kind: ProofKind = ProofKind.OWNER_MESSAGE,
    at: dt.datetime | None = None,
) -> OwnerProof:
    return OwnerProof(kind=kind, ref=ref, slack_id=slack_id, at=at or timezone.now())


def owner_dm(
    ts: str, *, user: str = OWNER_SLACK_ID, text: str = "yes, that is what I asked for"
) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel="D0OWNER", slack_ts=ts, text=text, overlay=FACTORY_OVERLAY, context=DmContext(user_id=user)
    )
    assert row is not None
    return row


def summary_of(text: str) -> str:
    return f"agent summary {short_digest(digest(text))}"


def owner_says(text: str = ONE_CHANGELOG_REQUEST, *, key: str | None = None, summary: str = "") -> OwnerAskMessage:
    return OwnerAskMessage.objects.capture(
        fingerprint=fingerprint_of(text),
        source=AskSource.SLACK_DM,
        durable_key=key or f"slack:t3-teatree:{next(_KEYS)}.000100",
        asker=Operator.objects.admins().get(),
        origin=Origin(summary=summary),
    )


def says_and_files(
    text: str = ONE_CHANGELOG_REQUEST, *, summary: str = "", ticket: Ticket | None = None, ask: OwnerAsk | None = None
) -> OwnerAsk:
    return owner_says(text, summary=summary or summary_of(text)).file(ticket=ticket, ask=ask)


def filed_ask(text: str = ONE_CHANGELOG_REQUEST, *, summary: str = "") -> OwnerAsk:
    return says_and_files(text, summary=summary)


def confirmed(ask: OwnerAsk) -> OwnerAsk:
    """An owner ask whose reading an admin confirmed, so its worker may build."""
    reading = "Will do: the thing asked / Will not do: anything more / Touches: nothing else"
    version = ask.propose_version(VersionKind.RESTATEMENT, reading, author=Actor.AGENT)
    with core_agrees_on_the_owner():
        accept_version(version, owner_proof(), confirmer=f"slack:{OWNER_SLACK_ID}")
    ask.refresh_from_db()
    return ask


def raised_obligation(
    words: str = "Rebase the stale review branch onto main.", *, origin: str = "scanner", key: str | None = None
) -> OwnerAsk:
    return raise_obligation(
        Obligation(origin=origin, requester=f"{origin}-bot", key=key or f"{origin}:{next(_KEYS)}", what=words)
    )


def answered_card(answer: str = "yes") -> DeferredQuestion:
    asked = DeferredQuestion.objects.create(question="Narrow the patch?")
    answered = asked.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


PATH = (AskState.PLANNED, AskState.IN_FLIGHT, AskState.DELIVERED, AskState.ACKNOWLEDGED)
_EVIDENCE = {AskState.DELIVERED: Evidence(RefKind.FILE, "/tmp/x", "sha256:abc")}


def advance_to(ask: OwnerAsk, state: AskState) -> OwnerAsk:
    if state is AskState.WITHDRAWN:
        ask.withdraw(owner_proof())
        return ask
    for step in PATH[: PATH.index(state) + 1] if state is not AskState.ASKED else ():
        if step is AskState.ACKNOWLEDGED:
            ask.acknowledge(owner_proof())
        else:
            ask.advance(step, _EVIDENCE.get(step, Evidence(RefKind.NOTE, "step")), actor=Actor.AGENT)
    return ask


def ask_in(state: AskState) -> OwnerAsk:
    return advance_to(filed_ask(), state)
