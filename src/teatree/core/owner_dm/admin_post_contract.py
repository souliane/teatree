"""The one check every message the factory sends to an admin passes right before it leaves.

A card is checked by ``QuestionCard.problems``, a thread reply by the coordinator answer contract registered under
:data:`REPLY_CHECK`, and every message by the rules on the text itself. A message that fails is not posted: the
refusal is recorded on the factory health signals with the producer's name, and the send raises. A card is reworded
before it gets here; one whose breach of the wording rules is noted on it goes out as written.
"""

import hashlib
import inspect
import re
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise

from teatree.core import notify_targets
from teatree.core.modelkit.card_composition import goes_out_as_written
from teatree.core.modelkit.gate_registry import REPLY_CHECK, get_resolver
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.modelkit.question_card import QuestionCard, internal_shorthand
from teatree.core.modelkit.reask_cadence import REMINDER_HEAD
from teatree.core.models import Task, ThreadBinding
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_card_recording import subject_refusal
from teatree.core.models.owner_card_subject import TicketReferences
from teatree.core.notify_types import RefusedTextError
from teatree.core.owner_dm.admin_post_findings import clear_refusals, record_refusal
from teatree.core.owner_question_message import owner_question_text
from teatree.core.publishing.slack_blocks import block_texts
from teatree.loop.owner_identity import mentioned_user_ids
from teatree.types import RawAPIDict

_RECENT_POSTS = 256

_CARD_REF = re.compile(r"^(?:<@[\w-]+> )?ref: question (\d+)\b", re.MULTILINE)
_LINK = re.compile(r"<https?://[^>\s]+>|https?://\S+")
_LABELLED_LINK = re.compile(r"<https?://[^\s|>]+\|[^>]*>")
_CUT = re.compile(r"(?:\.\.\.|…)(?=[\s*_)\]\"'`]*(?:$|[|>]))", re.MULTILINE)
_HOLDING = re.compile(
    r"\b(?:can'?t|cannot|can not) answer(?: (?:you|it|this))? (?:right )?now\b"
    r"|\byour message is (?:saved|kept)\b|\bnobody can answer\b|\bas soon as (?:that|this|it) is fixed\b"
    r"|\bI(?:'m| am)? remind(?:ing)? you\b",
    re.IGNORECASE,
)
_MENTION = re.compile(r"<[@#!][^>]*>")
_GROUP_MENTION = re.compile(r"<!(?:channel|here|everyone|subteam\^[^>|]*)(?:\|[^>]*)?>")
_NAMES_WORK = re.compile(r"\b(?:tickets?|issues?|tasks?|merge requests?|pull requests?|MRs?|PRs?)\b", re.IGNORECASE)
_NUMBER_ONLY = re.compile(r"(?:(?:\b[\w.-]+)?[#!]\d+\b|\b(?:issues?|tasks?)[: ]\d+\b)(?!\s*\()", re.IGNORECASE)
_NESTED_ASIDE = re.compile(r"\([^()]*\(")
_FILLER = re.compile(r"\bnothing (?:more )?to do\b|\bno action (?:is )?(?:needed|required)\b", re.IGNORECASE)
MAX_SHORT_POST = 280
_PLACEHOLDER = re.compile(r"<(?![@#!]|https?:)[a-z][\w -]*>")
_PARAGRAPH_END = re.compile(r"[.!?:;)\]>*_`\"']$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*•>]|\d+[.)])\s")
_TRANSPORT_MODULES = re.compile(
    r"^teatree\.(?:backends\.slack|messaging|core\.(?:owner_dm\.admin_post_contract|notify|notify_targets|owner_dm\.ticket_dm_delivery"
    r"|reply_transport|on_behalf_egress))(?:\.|$)"
)


class Rule(StrEnum):
    SUBJECT = "it names what it is about with its title and a link"
    NOTHING_CUT = "nothing is cut short"
    UNFILLED = "every placeholder is filled in"
    PLAIN_WORDS = "plain words, no internal shorthand"
    NO_CHATTER = "no stall, holding or reminder chatter"
    QUESTION_IS_A_CARD = "a question to an admin is a card"
    CARD = "the card keeps the card rules"
    CARD_STILL_WAITS = "an answered or dismissed card is not posted again"
    REPLY = "a reply keeps the coordinator answer contract"
    NO_HARD_BREAKS = "no line break inside a sentence"
    PROPORTION = "a post with little to say is one short line"
    NOT_TWICE = "the same text is not posted twice in one thread"
    ONE_MENTION = "a card or reminder mentions exactly one person, and no post mentions a group"


@dataclass(frozen=True, slots=True)
class Problem:
    rule: Rule
    detail: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.detail}"


@dataclass(frozen=True, slots=True)
class AdminMessage:
    """What leaves for an admin: a new post, or (``replaces`` set) an edit of a message already posted."""

    channel: str
    text: str
    thread_ts: str = ""
    blocks: list[RawAPIDict] | None = None
    replaces: str = ""

    def card_ref(self) -> int | None:
        found = _CARD_REF.search(self.text)
        return int(found.group(1)) if found else None


class AdminPostRefusedError(RefusedTextError):
    """A message bound for an admin broke the contract; it was not posted."""

    def __init__(self, producer: str, problems: list[Problem]) -> None:
        self.producer = producer
        self.problems = problems
        super().__init__(f"{producer}: message to an admin refused: " + "; ".join(map(str, problems)))


_posted: deque[str] = deque(maxlen=_RECENT_POSTS)


def reset_recent_posts() -> None:
    _posted.clear()


def admin_bound(channel: str) -> bool:
    """Whether *channel* is the admin card channel or the configured admin's private chat, read without the ORM."""
    if not channel:
        return False
    known = {
        notify_targets.admin_card_channel(),
        notify_targets.resolve_user_channel(),
        notify_targets.resolve_user_id(),
    }
    return channel in known - {""}


def check(message: AdminMessage) -> None:
    """Refuse *message* when it is bound for an admin and breaks a rule; remember a passed thread post."""
    if not admin_bound(message.channel):
        return
    if found := problems(message):
        producer = _producer()
        record_refusal(producer, found)
        raise AdminPostRefusedError(producer, found)
    if message.thread_ts and not message.replaces:
        _posted.append(_fingerprint(message))


def delivered(message: AdminMessage, answer: RawAPIDict) -> None:
    """Close the refusal findings of the producer whose admin-bound *message* Slack took."""
    if answer.get("ok") and admin_bound(message.channel):
        clear_refusals(_producer())


def problems(message: AdminMessage) -> list[Problem]:
    ref = message.card_ref()
    card = DeferredQuestion.objects.filter(pk=ref).first() if ref is not None else None
    as_written = card is not None and goes_out_as_written(card.evidence)
    shown = () if as_written else (message.text, *block_texts(message.blocks or []))
    found = list(dict.fromkeys(problem for text in shown for problem in text_problems(text)))
    found += _mention_problems(message)
    if ref is not None:
        found += _card_problems(ref, card, message)
    elif not message.replaces:
        found += _prose_problems(message)
    if message.thread_ts and not message.replaces and _fingerprint(message) in _posted:
        found.append(Problem(Rule.NOT_TWICE, "this text was already posted in this thread"))
    return found


def _mention_problems(message: AdminMessage) -> list[Problem]:
    shown = "\n".join((message.text, *block_texts(message.blocks or [])))
    if group := _GROUP_MENTION.search(shown):
        return [Problem(Rule.ONE_MENTION, f"{group.group(0)!r} mentions a group")]
    asks = not message.replaces and (message.card_ref() is not None or REMINDER_HEAD in shown)
    if asks and (people := len(mentioned_user_ids(shown))) != 1:
        return [Problem(Rule.ONE_MENTION, f"it mentions {people} people, and a card or reminder mentions exactly one")]
    return []


def text_problems(text: str) -> list[Problem]:
    """The rules any text breaks whoever sends it: cut, unfilled, chatter, a sentence broken across lines."""
    shown = _unquoted(text)
    found: list[Problem] = []
    if cut := _CUT.search(shown):
        found.append(Problem(Rule.NOTHING_CUT, f"the text ends a line or a title with {cut.group(0)!r}"))
    if placeholders := _PLACEHOLDER.findall(shown):
        found.append(Problem(Rule.UNFILLED, f"{', '.join(dict.fromkeys(placeholders))} was never filled in"))
    if holding := _HOLDING.search(shown):
        found.append(Problem(Rule.NO_CHATTER, f"{holding.group(0)!r} tells an admin about a stall instead of acting"))
    if broken := _broken_line(shown):
        found.append(Problem(Rule.NO_HARD_BREAKS, f"a sentence is broken after {broken!r}"))
    return found


def reminder_bullet_problems(line: str) -> list[Problem]:
    bullet = AdminMessage(channel="", text=line)
    reminder = AdminMessage(channel="", text=f"{REMINDER_HEAD}\n{line}")
    return [*text_problems(line), *_mention_problems(bullet), *_prose_problems(reminder)]


def _prose_problems(message: AdminMessage) -> list[Problem]:
    plain = _unquoted(_MENTION.sub(" ", _LABELLED_LINK.sub(" link ", message.text)))
    found: list[Problem] = []
    answer = bool(message.thread_ts) and _coordinator_thread(message.channel, message.thread_ts)
    if not answer and (tokens := internal_shorthand(plain)):
        found.append(Problem(Rule.PLAIN_WORDS, f"say {', '.join(tokens)} in plain words"))
    if not answer and (jargon := QuestionCard.factory_jargon(plain)):
        found.append(Problem(Rule.PLAIN_WORDS, f"say {jargon!r} in plain words"))
    if message.thread_ts:
        if answer:
            found += [Problem(Rule.REPLY, problem) for problem in _reply_problems(_unquoted(message.text))]
        return found
    found += _subject_problems(message.text)
    found += _proportion_problems(message.text)
    if "?" in _LINK.sub("", plain):
        found.append(Problem(Rule.QUESTION_IS_A_CARD, "a question in prose; record it as a card"))
    return found


def _as_read(text: str) -> str:
    """*text* as an admin reads it: a labelled link is its words, a bare link and a mention are nothing."""
    labelled = re.sub(r"<https?://[^\s|>]+\|([^>]*)>", r"\1", text)
    return _unquoted(_MENTION.sub(" ", _LINK.sub(" ", labelled)))


def _subject_problems(text: str) -> list[Problem]:
    """A ticket or merge request is named by its title as a link; a post about neither needs no link."""
    read = _as_read(text)
    if numbered := _NUMBER_ONLY.search(read) or next(iter(TicketReferences.bare(read)), None):
        return [
            Problem(Rule.SUBJECT, f"{numbered.group(0)!r} names its subject by number only; give its title as a link")
        ]
    if _NAMES_WORK.search(read) and not _LINK.search(text):
        return [Problem(Rule.SUBJECT, "it is about a ticket or merge request but carries no link to it")]
    return []


def _proportion_problems(text: str) -> list[Problem]:
    read = _as_read(text)
    found: list[Problem] = []
    if _NESTED_ASIDE.search(read):
        found.append(Problem(Rule.PROPORTION, "it explains its trigger in nested asides; say only what happened"))
    if filler := _FILLER.search(read):
        found.append(Problem(Rule.PROPORTION, f"{filler.group(0)!r} is filler; say what is needed, or nothing"))
    if "\n" not in text.strip() and len(read) > MAX_SHORT_POST:
        found.append(
            Problem(Rule.PROPORTION, f"one paragraph of {len(read)} characters; keep what matters to one line")
        )
    return found


def _card_problems(ref: int, row: DeferredQuestion | None, message: AdminMessage) -> list[Problem]:
    if row is None:
        return [Problem(Rule.CARD, f"the card names question {ref}, which is not recorded")]
    if message.replaces:
        return []
    if not row.is_pending:
        return [Problem(Rule.CARD_STILL_WAITS, f"question {ref} is {row.status}")]
    return [Problem(Rule.CARD, problem) for problem in card_rule_problems(row)]


def card_rule_problems(row: "DeferredQuestion") -> list[str]:
    """What ``QuestionCard.problems`` finds in *row* as shown; a row recorded before cards has no card to check.

    A card that goes out as written is read for what it asks alone.
    """
    card = QuestionCard.from_row(row.evidence, row.options_json)
    if card is None:
        return []
    find = card.content_problems if goes_out_as_written(row.evidence) else card.problems
    return [*subject_refusal(card), *find(owner_question_text(row))]


def _coordinator_thread(channel: str, thread_ts: str) -> bool:
    """Whether the thread is a coordinator conversation, whose replies are the model's own words."""
    tickets = ThreadBinding.objects.filter(channel=channel, thread_ts=thread_ts).values("ticket_id")
    return Task.objects.filter(ticket_id__in=tickets, phase=COORDINATING_PHASE).exists()


def _reply_problems(text: str) -> list[str]:
    found = get_resolver(REPLY_CHECK)(text)
    if not isinstance(found, list):
        msg = f"the {REPLY_CHECK} resolver returned {type(found).__name__}, not a list of problems"
        raise TypeError(msg)
    return [str(problem) for problem in found]


def _unquoted(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))


def _broken_line(text: str) -> str:
    for line, following in pairwise(text.splitlines()):
        head, tail = line.rstrip(), following.strip()
        if not head or not tail or _LIST_ITEM.match(following) or "```" in head + tail:
            continue
        if not _PARAGRAPH_END.search(head) and tail[0].islower():
            return head.split()[-1]
    return ""


def _fingerprint(message: AdminMessage) -> str:
    text = " ".join(message.text.split())
    return hashlib.sha256(f"{message.channel}\0{message.thread_ts}\0{text}".encode()).hexdigest()


def _producer() -> str:
    """The module that built the message: the first caller outside the Slack transport and this contract."""
    frame = inspect.currentframe()
    while frame is not None:
        module = str(frame.f_globals.get("__name__", ""))
        if module and not _TRANSPORT_MODULES.match(module):
            return f"{module}.{frame.f_code.co_name}"
        frame = frame.f_back
    return "unknown"
