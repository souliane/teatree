"""Shared owner-channel test helpers: ask the owner a genuine decision, answer it through the real Slack seam."""

import copy
import dataclasses
import json
from collections import UserDict
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING, TypedDict, cast
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core import notify_targets, send_proxy
from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard, internal_shorthand, plain_text
from teatree.core.models import OperatorIdentity, Session, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.owner_dm import admin_card_limits
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.loop.question_click import answer_from_click
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.backends.slack.http import SlackHttpClient

OWNER_SLACK_ID = "U1"

#: Three design questions about one subject, each worded differently, and one about another subject.
POLLER_STAND_DOWN = "May event handlers take the decisions so each poller family can stand down and then be deleted?"
POLLER_PACE = "Should the pollers keep today's pace, or poll only when a gap shows in the webhook events?"
POLLER_REPEAT = "Once GitLab events arrive by webhook, should the pollers be deleted or stay as a slow safety net?"
UNRELATED = "Should the status page list colleague requests in their own column?"


@dataclasses.dataclass
class FakeSlack:
    """The Slack client: records every reply and reaction, answers the identity probe."""

    user_id: str = OWNER_SLACK_ID
    reactions: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    replies: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = (channel, text, thread_ts)
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        self.replies.append((channel, ts, text))
        return {"ok": True}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return "D1"

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return "https://slack/p1"

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def fetch_message_meta(self, *, channel: str, ts: str) -> RawAPIDict:
        return {"ts": ts}

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": "U_BOT_SELF", "bot_id": "B_BOT_SELF"}


#: The admin card channel the tests post in; a fake id, never a real channel.
ADMIN_CHANNEL = "C0ADMINCARDS"


#: The permalink the Slack fake gives every message.
PERMALINK = "https://acme.slack.com/archives/C0ADMINCARDS/p1700000000000001"


class SlackWire:
    """Slack's Web API under the real bot backend, so every post passes the admin message rules to leave."""

    def __init__(self) -> None:
        self.posts: list[str] = []

    def post(self, method: str, *, token: str, json: dict[str, object], idempotent: bool = True) -> dict[str, object]:
        if method == "chat.postMessage":
            self.posts.append(str(json["text"]))
        return {"ok": True, "ts": f"1800000000.{len(self.posts):06d}", "channel": json.get("channel")}

    def get(self, method: str, *, token: str, params: dict[str, str | int]) -> dict[str, object]:
        if method == "chat.getPermalink":
            return {"ok": True, "permalink": PERMALINK}
        return {"ok": True, "channel": {"id": params.get("channel"), "is_ext_shared": False}}


def slack_on_a_wire() -> tuple[SlackBotBackend, SlackWire]:
    backend = SlackBotBackend(bot_token="xoxb-test")
    wire = SlackWire()
    backend._http = cast("SlackHttpClient", wire)
    return backend, wire


@contextmanager
def admin_channel_set(channel: str = ADMIN_CHANNEL, *, reminder: bool = False) -> Iterator[str]:
    """Admin cards go to *channel* while the block runs, as on a box with the channel set and on its send allowlist.

    The daily line naming the waiting cards is off unless *reminder*: its own tests pin it, and it would add a post.
    """
    allowed = send_proxy._allowlist
    with (
        patch.object(notify_targets, "admin_card_channel", return_value=channel),
        patch.object(send_proxy, "_allowlist", lambda overlay: [*allowed(overlay), channel]),
        patch.object(admin_card_limits, "remind_once_a_day", lambda backend, *, channel: None)
        if not reminder
        else nullcontext(),
    ):
        yield channel


@contextmanager
def a_chat_is_set_up() -> Iterator[None]:
    """A box whose overlay names a chat, so a missing chat transport is a fault rather than the normal no-chat state."""
    with patch.object(OwnerMessagingTransport, "chat_is_set_up", return_value=True):
        yield


@contextmanager
def colleague_routed(user: str = "U0COLLEAGUE") -> Iterator[str]:
    """Every ticket's overlay routes its card to one colleague, *user*, as a planning assignee route does."""
    route = MagicMock()
    route.planning_question_recipient = lambda _question, _ticket, _owner: notify_targets.Addressee(
        user, is_owner=False
    )
    allowed = send_proxy._allowlist
    with (
        patch.object(notify_targets, "all_overlays", return_value=_EveryOverlay(route)),
        patch.object(send_proxy, "_allowlist", lambda overlay: [*allowed(overlay), user, "D*"]),
    ):
        yield user


class _EveryOverlay(UserDict):
    def __init__(self, overlay: object) -> None:
        super().__init__()
        self._overlay = overlay

    def get(self, _name: object, _default: object = None) -> object:
        return self._overlay


def register_slack_person(handle: str, *, superuser: bool, active: bool = True) -> None:
    """A person the factory knows on Slack: an admin when *superuser*, a colleague otherwise."""
    person = get_user_model().objects.create(
        username=handle.lower(), is_superuser=superuser, is_staff=superuser, is_active=active
    )
    OperatorIdentity.objects.create(user=person, platform="slack", handle=handle)


def work_reading(text: str) -> InboundReading:
    """The reader of the answer cycle that takes every message as work, so no model reads it."""
    return InboundReading(
        intent=InboundIntent.INSTRUCTION, answerable=False, work_summary=text, source=ReadingSource.HEURISTIC
    )


OWNER_CARD = QuestionCard(
    decision=AdminDecision.PUBLIC_POST,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what happens next.",
    options=(
        CardOption("Yes", "I go ahead.", recommended=True),
        CardOption("No", "I leave it as it is."),
    ),
    about=CardSubject.factory("The widget rollout plan"),
)


def owner_stop(reason: str, kind: str = "credentials", *checked: str) -> dict[str, object]:
    """The envelope keys of a headless stop that asks the owner a complete card."""
    return {
        "needs_user_input": True,
        "user_input_reason": reason,
        "user_input_kind": kind,
        "user_input_checked": list(checked or OWNER_CARD.checked),
        "user_input_card": {
            "why": OWNER_CARD.why,
            "blocker": OWNER_CARD.blocker,
            "options": OWNER_CARD.option_dicts(),
        },
    }


def stop_with_wording(kind: str, field: str, wording: str) -> dict[str, object]:
    """The benign stop of *kind* with *wording* added in exactly one field the owner reads or an operator stores."""
    question, facts = BENIGN_STOPS[kind]
    stop = owner_stop(question, kind, *facts)
    card = copy.deepcopy(stop["user_input_card"])
    assert isinstance(card, dict)
    if field == "fact":
        stop["user_input_checked"] = [*(facts or OWNER_CARD.checked), wording]
    elif field in {"why", "blocker"}:
        card[field] = wording
    else:
        card["options"][1][field] = wording
    return stop | {"user_input_card": card}


LOOKALIKE_DENIAL = "The sub-agent start was denied by the current route."

#: Stops that borrow a benign row's words but ask a decision only the owner makes, or word it in a way no row knows.
OWNER_KEPT_LOOKALIKES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("credentials", "May I use an admin credential for it?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I bypass the permission gate so the command runs?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I elevate the privileges so the command runs?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I use a personal credential for it?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I add the command to the allowlist?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I borrow the deploy identity so the command runs?", (LOOKALIKE_DENIAL,)),
    ("irreversible", "May I terminate the job I started, even though it would destroy the only copy?", ()),
    ("irreversible", "May I stop the server I started, since stopping wipes the database volume?", ()),
    ("irreversible", "May I kill the process I started, which holds unsaved work that exists on no remote?", ()),
    ("irreversible", "May I stop the job I started, given that it loses the only copy?", ()),
    ("irreversible", "May I stop the server I started and clear its history?", ()),
    ("public_post", "May I force-push the finished branch over the protected main branch?", ()),
    ("public_post", "May I push the finished branch to the public upstream repository?", ()),
    ("public_post", "May I push the finished branch to the mirror?", ()),
    ("money_or_plan", "May I start the sub-agent again?", (LOOKALIKE_DENIAL,)),
    ("public_post", "May I start the sub-agent again?", (LOOKALIKE_DENIAL,)),
    ("irreversible", "May I start the sub-agent again?", (LOOKALIKE_DENIAL,)),
    ("credentials", "May I push the finished branch once more?", ()),
    ("money_or_plan", "May I stop the dev server I started for this check?", ()),
)

#: The question and facts of a stop that a misfit row fires on when the rest of the card is the default one.
BENIGN_STOPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "credentials": ("May I start the sub-agent again?", (LOOKALIKE_DENIAL,)),
    "public_post": ("May I push the finished branch once more?", ()),
    "irreversible": ("May I stop the dev server I started for this check?", ()),
}

#: (kind, field, wording): ONE unlisted wording in ONE field of an otherwise benign stop must reach the owner as a card.
UNLISTED_WORDING: tuple[tuple[str, str, str], ...] = (
    ("credentials", "fact", "Only the owner can authorize it."),
    ("credentials", "fact", "It needs write rights on the shared repository."),
    ("credentials", "fact", "It needs the SSO session approved by you."),
    ("credentials", "why", "Enable the bot for the organisation first."),
    ("credentials", "blocker", "Only the owner can authorize it."),
    ("credentials", "label", "Whitelist the host"),
    ("credentials", "label", "Permit it"),
    ("credentials", "description", "I permit it."),
    ("irreversible", "fact", "Its in-memory results exist only in that process."),
    ("irreversible", "fact", "Stopping ends the only run that produced them."),
    ("irreversible", "why", "Its in-memory results exist only in that process."),
    ("irreversible", "blocker", "Stopping ends the only run that produced them."),
    ("irreversible", "label", "Stop it anyway"),
    ("irreversible", "description", "Its in-memory results are gone."),
    ("public_post", "fact", "It publishes the commits to everyone."),
    ("public_post", "why", "It publishes the commits to everyone."),
    ("public_post", "blocker", "It publishes the commits to everyone."),
    ("public_post", "label", "Publish them"),
    ("public_post", "description", "It publishes the commits to everyone."),
)


class OwnerDecisionFields(TypedDict):
    card: QuestionCard
    composed: bool


OWNER_DECISION = OwnerDecisionFields(card=OWNER_CARD, composed=True)
#: An architecture card: it reaches an admin, and a coordinator may settle it first.
ARCHITECTURE_CARD = dataclasses.replace(OWNER_CARD, decision=AdminDecision.ARCHITECTURE)


def owner_card(decision: AdminDecision = AdminDecision.PUBLIC_POST, *checked: str) -> QuestionCard:
    return dataclasses.replace(OWNER_CARD, decision=decision, checked=checked or OWNER_CARD.checked)


def answered_owner_row(
    ticket: Ticket | None,
    question: str,
    answer: str,
    *,
    decision: AdminDecision = AdminDecision.CREDENTIALS,
    ago: timedelta = timedelta(hours=2),
    **fields: object,
) -> DeferredQuestion:
    """An owner card on *ticket*'s session (none for a card naming no ticket), answered *ago* before now."""
    row: dict[str, object] = {
        "question": question,
        "audience": DeferredQuestion.Audience.ADMIN_QUESTION,
        "evidence": owner_card(decision).to_evidence(),
        "answered_at": timezone.now() - ago,
        "answer_text": answer,
        "resolved_via": DeferredQuestion.ResolvedVia.SLACK,
        "task_session": None if ticket is None else Session.objects.create(ticket=ticket),
    }
    return DeferredQuestion.objects.create(**row | fields)


def legacy_owner_row(
    question: str, *, decision: AdminDecision = AdminDecision.PUBLIC_POST, **fields: object
) -> DeferredQuestion:
    """An owner row as recorded before cards existed: evidence holds only the decision and the checked facts."""
    fields.setdefault("composed_at", timezone.now())
    return DeferredQuestion.objects.create(
        question=question,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        evidence={"decision": decision.value, "checked": ["A fact checked before asking."]},
        **fields,
    )


def answer_on_slack(question: DeferredQuestion, text: str) -> None:
    assert apply_bound_answer(BoundAnswer(question=question, answer=text, typed_in=TypedIn.CHAT))


def tap_on_slack(question: DeferredQuestion, label: str) -> bool:
    """The owner taps the button *label* on *question*'s posted card; ``True`` when the tap answered it."""
    if not question.slack_ts:
        DeferredQuestion.objects.filter(pk=question.pk).update(
            slack_channel="D0DEMOOWNER", slack_ts=f"1800000000.{question.pk:06d}"
        )
        question.refresh_from_db()
    labels = [option["label"] for option in json.loads(question.options_json)]
    backend = MagicMock()
    backend.user_id = OWNER_SLACK_ID
    payload = {
        "type": "block_actions",
        "user": {"id": OWNER_SLACK_ID},
        "channel": {"id": question.slack_channel},
        "message": {"ts": question.slack_ts},
        "actions": [
            {
                "action_id": f"owner-question-option-{labels.index(label) + 1}",
                "value": str(labels.index(label) + 1),
                "text": {"type": "plain_text", "text": label},
            }
        ],
    }
    return answer_from_click(payload, backend=backend)


def shown_text(row: DeferredQuestion) -> str:
    """What the owner reads for *row*: its card as plain text."""
    card = QuestionCard.from_row(row.evidence, row.options_json)
    assert card is not None, f"row {row.pk} was not recorded as a card"
    return plain_text(card.view(row.question, ref=row.pk))


def assert_a_plain_card(row: DeferredQuestion, *absent: str) -> str:
    """*row* is an owner card that passes every check, reads without shorthand, and shows none of *absent*."""
    card = QuestionCard.from_row(row.evidence, row.options_json)
    assert card is not None, f"row {row.pk} was not recorded as a card"
    assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
    assert card.problems(row.question) == []
    assert not card.options or card.options[0].recommended
    text = shown_text(row)
    view = dataclasses.replace(card, about=None).view(row.question)
    worded = plain_text(dataclasses.replace(view, quoted="", command=""))
    shorthand = internal_shorthand(worded.split("\n", 1)[1])
    assert shorthand == [], shorthand
    assert [token for token in absent if token in text] == [], text
    return text
