"""The dashboard's chat: a person's conversations with the coordinator, and the one that is open."""

import datetime as dt
from dataclasses import dataclass

from teatree.core.modelkit.question_card import LABELLED_LINK
from teatree.core.owner_dm.dashboard_channel import FACTORY_VOICE, Conversation, DashboardMessaging
from teatree.types import RawAPIDict, ts_seconds

COORDINATOR = "Coordinator"
#: What the address names instead of a conversation to start another one.
NEW_THREAD = "new"
#: Conversations listed before "Show older conversations".
THREAD_ROWS = 30
_OPENING_CHARS = 90


@dataclass(frozen=True, slots=True)
class ChatMessage:
    sender: str
    mine: bool
    said_at: dt.datetime
    body: str


@dataclass(frozen=True, slots=True)
class ChatThread:
    key: str
    opening: str
    last_sender: str
    last_at: dt.datetime
    is_open: bool


@dataclass(frozen=True, slots=True)
class ChatView:
    threads: tuple[ChatThread, ...]
    older: int
    #: The open conversation's key; empty while a new one is written.
    open_key: str
    subject: str
    messages: tuple[ChatMessage, ...]
    #: Whether the person opened this conversation, or it is the newest one shown beside the list.
    chosen: bool
    waits_for_answer: bool


def build_chat(channel: DashboardMessaging, person: str, *, admin: bool, thread: str, every: bool = False) -> ChatView:
    """*person*'s conversations, newest first, with the one *thread* names open, else the newest."""
    conversations = channel.conversations(person, admin=admin)
    ordered = sorted(conversations, key=lambda conversation: _said_at(_messages(conversation)[-1]), reverse=True)
    chosen = next((found for found in ordered if found.opening["ts"] == thread), None)
    opened = None if thread == NEW_THREAD else chosen or next(iter(ordered), None)
    listed = ordered if every else ordered[:THREAD_ROWS]
    messages = tuple(_message(said, person) for said in _messages(opened)) if opened else ()
    return ChatView(
        threads=tuple(_thread(found, person, is_open=found is opened) for found in listed),
        older=len(ordered) - len(listed),
        open_key=str(opened.opening["ts"]) if opened else "",
        subject=_first_line(str(opened.opening["text"])) if opened else "New conversation",
        messages=messages,
        chosen=chosen is not None or thread == NEW_THREAD,
        waits_for_answer=bool(opened) and _messages(opened)[-1]["user"] != FACTORY_VOICE,
    )


def _messages(conversation: Conversation) -> tuple[RawAPIDict, ...]:
    return (conversation.opening, *conversation.replies)


def _said_at(said: RawAPIDict) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts_seconds(said["ts"], strict=True), tz=dt.UTC)


def _sender(said: RawAPIDict, person: str) -> str:
    """Who speaks, as a reader names them: a person's key is ``<forge>:<handle>``, of which the handle is a name."""
    user = str(said["user"])
    if user == FACTORY_VOICE:
        return COORDINATOR
    return "You" if user == person else user.rpartition(":")[2]


def _message(said: RawAPIDict, person: str) -> ChatMessage:
    return ChatMessage(_sender(said, person), said["user"] == person, _said_at(said), str(said["text"]))


def _thread(conversation: Conversation, person: str, *, is_open: bool) -> ChatThread:
    last = _messages(conversation)[-1]
    opening = conversation.opening
    return ChatThread(
        str(opening["ts"]), _first_line(str(opening["text"])), _sender(last, person), _said_at(last), is_open
    )


def _first_line(text: str) -> str:
    """The opening words of *text* as plain words: a link is its label, and no mark of code or bold is left."""
    line = next((line for line in LABELLED_LINK.sub(r"\1", text).splitlines() if line.strip()), "")
    return line.replace("`", "").replace("*", "").strip()[:_OPENING_CHARS]
