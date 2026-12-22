"""Owner-card thread helpers shared by the Slack answer tests: the backend, a card, an owner reply and one cycle."""

from dataclasses import dataclass, field, replace

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, PendingChatInjection, Task
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.types import RawAPIDict
from tests._owner_channel import ARCHITECTURE_CARD, OWNER_SLACK_ID
from tests.teatree_loop.slack_answer.test_cycle import RecordingBackend as ThreadBackend

CHANNEL = "D1"


@dataclass
class Backend(ThreadBackend):
    updates: list[dict[str, object]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    read_error: bool = False
    auth_user_id: str = "UBOT"

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": self.auth_user_id, "bot_id": "B_BOT_SELF"}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        self.reads.append(thread_ts)
        if self.read_error:
            message = "Slack read refused"
            raise RuntimeError(message)
        return super().fetch_thread_replies(channel=channel, thread_ts=thread_ts)

    def update_message(self, *, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        self.updates.append({"channel": channel, "ts": ts, "text": text, "blocks": blocks})
        return {"ok": True}


def _reader(text: str) -> InboundReading:
    return InboundReading(
        intent=InboundIntent.QUESTION if "?" in text else InboundIntent.INSTRUCTION,
        answerable=False,
        work_summary=text,
        source=ReadingSource.HEURISTIC,
    )


def action_card(ts: str) -> DeferredQuestion:
    action = ActionRequest(kind=OwnerActionKind.VOID, target="99999", binding="digest")
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The checkout changed.",),
        blocker="Only the owner may accept this state.",
        why="The factory stopped before writing.",
        options=(CardOption("Accept", "I record this state.", recommended=True), CardOption("Decline", "It stays.")),
        action=action,
        about=CardSubject.factory("The widget checkout"),
    )
    row = DeferredQuestion.record("Accept this checkout?", dedupe_marker=action_marker(action), card=card)
    assert row.mark_mirrored(channel=CHANNEL, slack_ts=ts)
    return row


def open_card(ts: str) -> DeferredQuestion:
    card = replace(
        ARCHITECTURE_CARD,
        options=(CardOption("Approve", "I go ahead.", recommended=True), CardOption("Decline", "I leave it.")),
    )
    return DeferredQuestion.record("Approve the change?", slack_channel=CHANNEL, slack_ts=ts, card=card)


@dataclass(frozen=True)
class Sender:
    user: str = OWNER_SLACK_ID
    channel: str = CHANNEL


OWNER_IN_THE_DM = Sender()


def owner_event(
    backend: Backend, *, ts: str, root: str, text: str = "approve", sender: Sender = OWNER_IN_THE_DM
) -> PendingChatInjection | None:
    raw: RawAPIDict = {
        "type": "message",
        "channel_type": "im" if sender.channel.startswith("D") else "channel",
        "ts": ts,
        "thread_ts": root,
        "user": sender.user,
        "channel": sender.channel,
        "text": text,
    }
    SlackDmRecorder(backend=backend).record_events([raw])
    return PendingChatInjection.objects.filter(slack_ts=ts).first()


def run_cycle(backend: Backend):
    return run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=_reader)


def assert_one_coordinator_task(card: DeferredQuestion, reply_timestamps: list[str]) -> Task:
    task = Task.objects.get(phase="coordinating")
    assert task.status == Task.Status.PENDING
    assert task.slack_origin["channel"] == CHANNEL
    assert task.slack_origin["slack_ts"] == card.slack_ts
    assert set(task.slack_origin["coalesced_ts"]) == set(reply_timestamps)
    return task
