"""Slack cards settled in a thread, with the people and the factory's lines under them, for the dream's card tests."""

import itertools
import json
from datetime import timedelta

from django.utils import timezone

from teatree.core.models import DeferredQuestion, PendingChatInjection, ReplyDispatch
from tests._incoming_event_handlers import pending_review_event
from tests._owner_channel import register_slack_person

ADMIN = "U0ADMIN"
COLLEAGUE = "U0COLLEAGUE"
STRANGER = "U0STRANGER"
CHANNEL = "C0ADMINS"
ROOT_TS = "1700000000.000100"
_counter = itertools.count(1)


def register_people() -> None:
    register_slack_person(ADMIN, superuser=True)
    register_slack_person(COLLEAGUE, superuser=False)


YES_OR_NO = json.dumps([{"label": "Yes"}, {"label": "No"}])


def settled_card(
    question: str = "Shall I raise the retry limit?",
    *,
    created_ago: timedelta = timedelta(hours=5),
    waited: timedelta = timedelta(hours=2),
    **fields: object,
) -> DeferredQuestion:
    created = timezone.now() - created_ago
    row: dict[str, object] = {
        "question": question,
        "options_json": YES_OR_NO,
        "slack_channel": CHANNEL,
        "slack_ts": ROOT_TS,
        "thread_ts": ROOT_TS,
        "created_at": created,
        "answered_at": created + waited,
        "answer_text": "Yes",
        "resolved_via": DeferredQuestion.ResolvedVia.SLACK,
    }
    return DeferredQuestion.objects.create(**row | fields)


def reply(text: str, *, user_id: str = ADMIN, ts: str, root: str = ROOT_TS, ago: timedelta) -> PendingChatInjection:
    return PendingChatInjection.objects.create(
        overlay="t3-teatree",
        channel=CHANNEL,
        slack_ts=ts,
        thread_ts=root,
        user_id=user_id,
        text=text,
        received_at=timezone.now() - ago,
    )


def factory_answer(text: str, *, root: str = ROOT_TS, ago: timedelta) -> ReplyDispatch:
    number = next(_counter)
    return ReplyDispatch.objects.create(
        event=pending_review_event(f"slack:card-{number}"),
        target_ref=f"{CHANNEL}/{root}",
        action_name="post_reply",
        idempotency_key=f"card-answer-{number}",
        status=ReplyDispatch.Status.SENT,
        body=text,
        dispatched_at=timezone.now() - ago,
    )
