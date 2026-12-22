"""The coordinator's answer contract and the two hard lines of its reading of the admin's message.

:func:`check` is the one text check of a coordinator reply: the single admin-message gate calls it, and the turn end
asks for one rewrite with the same words. Every comparison of a reading's kind lives in :func:`blocks_actions` and
:func:`standing_rule_line`, so no other code can branch on it.
"""

import re
from collections.abc import Mapping, Sequence
from typing import cast

from teatree.agents.coordinator_capabilities import capabilities_for
from teatree.agents.coordinator_workdir import coordinator_workdir
from teatree.agents.result_payloads import answer_text, no_reply_reason
from teatree.agents.result_schema_answering import ReadingKind
from teatree.agents.standing_rules import capture_standing_rule
from teatree.core.answering.coordinator_actions import ActionRefusedError, drop_captured_rule, owner_message
from teatree.core.modelkit.phases import COORDINATING_PHASE, is_coordinating
from teatree.core.modelkit.question_card import JARGON_WORDS, QuestionCard
from teatree.core.modelkit.shorthand_repair import without_internal_shorthand
from teatree.core.models import Task
from teatree.core.models.asker import same_admin
from teatree.core.models.types import SlackAnswerContext
from teatree.core.owner_dm.dashboard_channel import on_dashboard
from teatree.core.reference_linkifier import slack_link_unique_refs

MAX_LINES = 8
MAX_CHARS = 700
READING_OVERRULES_KEY = "reading_overrules"
_REFUSAL_HEAD = "missing required evidence for phase 'coordinating': "
_STANDING_RULE_LINE = (
    "Read as: standing rule {rule}, asked on its card: always or just this once. Nothing is done before."
)
_DROPPED_RULE_LINE = "Read again as a one-off order: dropped rule {rule}, it was never admitted."
_FULL_TEXT = "Full text: {path}"
_OWN_LINES = tuple(line.partition("{")[0] for line in (_STANDING_RULE_LINE, _DROPPED_RULE_LINE, _FULL_TEXT))
_LINK = re.compile(r"<[^>]*>|https?://\S+")
_PROMISE = re.compile(r"\b(?:I will|I[\u2019']ll|I am going to|I[\u2019']m going to|later)\b", re.IGNORECASE)
_ROW_ID = re.compile(
    r"\bTODO-\d+|(?<![\w&])[#!]\d+\b|\b(?:card|ticket|task|rule|question|issue|note|request)s?\s+#?\d+\b",
    re.IGNORECASE,
)
_NOT_CHECKED = re.compile(r"\bnot\s+(?:yet\s+)?(?:checked|verified)\b", re.IGNORECASE)
_TOOL_READABLE = re.compile(
    r"\b(?:main|origin|sha|commit|branch|merge requests?|MRs?|pull requests?|PRs?|issues?|tickets?|pipelines?|CI"
    r"|cards?|tasks?|database|skills?|settings?)\b",
    re.IGNORECASE,
)
_SAYS_WHY = re.compile(r"\b(?:because|since|no tool|cannot|can[\u2019']t|can not)\b", re.IGNORECASE)

_QUESTION_PROBLEM = (
    "never a question in the reply text: a decision only the admin can make goes on a card "
    "(`needs_user_input` with its card), and you decide everything else yourself"
)
_PROMISE_PROBLEM = (
    "a promise ('I will', 'later') names the row that carries it: a TODO, card or ticket number, or a link"
)
_NOT_CHECKED_PROBLEM = (
    "read what a tool can read (origin/main, the forge, the control database, your skills) this turn; "
    "'not checked' is only for what no tool of yours can read, and then the reply says why"
)
_JARGON_PROBLEM = "say in plain words what happens instead of factory words an admin cannot read ({words})"
_BARE_REF = re.compile(r"(?<![\w&/])[#!]\d+\b(?!\s*\()")
_BARE_REF_PROBLEM = (
    "write each merge request or issue you name as its full link ({refs}): a bare number is dropped before it is sent"
)


def contract_problem(text: str) -> str:
    """Why *text* is too long, in wording that holds no count so the session is asked to rewrite it once."""
    stripped = text.strip()
    if len(stripped.splitlines()) <= MAX_LINES and len(stripped) <= MAX_CHARS:
        return ""
    return f"your answer must be at most {MAX_LINES} lines and {MAX_CHARS} characters; shorten it"


def check(reply: str) -> list[str]:
    """What keeps *reply* from reaching an admin as a coordinator reply, one entry per broken rule, else ``[]``."""
    raw = reply.strip().splitlines()
    lines = [_LINK.sub(" link ", line) for line in raw]
    problems = [
        contract_problem(reply),
        _QUESTION_PROBLEM if any("?" in line for line in lines) else "",
        _PROMISE_PROBLEM if any(_unowned_promise(line) for line in raw) else "",
        _NOT_CHECKED_PROBLEM if any(_unexplained_not_checked(line) for line in lines) else "",
        _jargon_problem(lines),
        _bare_ref_problem(lines),
    ]
    return [problem for problem in problems if problem]


def _bare_ref_problem(lines: Sequence[str]) -> str:
    refs = sorted({ref for line in lines for ref in _BARE_REF.findall(line)})
    return _BARE_REF_PROBLEM.format(refs=", ".join(refs)) if refs else ""


def _unowned_promise(line: str) -> bool:
    return bool(_PROMISE.search(_LINK.sub(" ", line))) and not (_ROW_ID.search(line) or _LINK.search(line))


def _unexplained_not_checked(line: str) -> bool:
    return bool(_NOT_CHECKED.search(line)) and (bool(_TOOL_READABLE.search(line)) or not _SAYS_WHY.search(line))


def _jargon_problem(lines: Sequence[str]) -> str:
    words = sorted(
        {word for line in lines for word in re.findall(r"[^\W_]+", line.casefold()) if word.startswith(JARGON_WORDS)}
    )
    return _JARGON_PROBLEM.format(words=", ".join(words)) if words else ""


def _reading(answer: object) -> Mapping[str, object]:
    reading = answer.get("reading") if isinstance(answer, Mapping) else None
    return reading if isinstance(reading, Mapping) else {}


def blocks_actions(answer: object) -> bool:
    reading = _reading(answer)
    return reading.get("kind") == ReadingKind.UNCLEAR or reading.get("sure") is False


def standing_rule_line(task: Task, answer: object, phase: str) -> str:
    """Apply the reading of *task*'s turn, or its overrule of the turn before in its thread, and say so in one line.

    A sure standing reading captures the admin's words once as a ``CAPTURED`` Directive (their always answer admits
    it, never this). A sure one-off or standing overrule is appended to the ticket's audit and acts on the earlier
    words. Only a run that answers an admin reads their words this way.
    """
    if (
        not is_coordinating(phase or task.phase)
        or blocks_actions(answer)
        or capabilities_for(task.slack_answer_context()).read_only
    ):
        return ""
    reading = _reading(answer)
    kind = reading.get("kind")
    read = task
    if reading.get("overrules") is True:
        if kind not in {ReadingKind.ONE_OFF, ReadingKind.STANDING_RULE} or reading.get("sure") is not True:
            return ""
        overruled = _overruled_turn(task)
        if overruled is None:
            return ""
        read = overruled
        _record_overrule(read, reading, by=task)
    if kind != ReadingKind.STANDING_RULE:
        return _dropped_rule_line(read) if read is not task else ""
    words = owner_message(read).strip()
    rule = capture_standing_rule(read.pk, words, confirmed=read is not task) if words else None
    return "" if rule is None else _STANDING_RULE_LINE.format(rule=rule)


def _thread(task: Task) -> tuple[object, object]:
    context = task.slack_answer_context()
    return context.get("channel"), context.get("slack_ts")


def _overruled_turn(task: Task) -> Task | None:
    """The turn before *task* in its thread, when it answered the same admin; only that admin's words are read."""
    earlier = Task.objects.filter(ticket_id=task.ticket_id, phase=COORDINATING_PHASE, pk__lt=task.pk).order_by("-pk")
    turn = next((turn for turn in earlier if _thread(turn) == _thread(task)), None)
    return turn if turn is not None and same_admin(_own_origin(turn), _own_origin(task)) else None


def _own_origin(task: Task) -> SlackAnswerContext:
    """The asker *task*'s own message recorded, never one its ticket kept from another message."""
    return cast("SlackAnswerContext", task.slack_origin if isinstance(task.slack_origin, dict) else {})


def _record_overrule(turn: Task, reading: Mapping[str, object], *, by: Task) -> None:
    entry = {"turn": turn.pk, "overruled_by": by.pk, **{k: v for k, v in reading.items() if k != "overrules"}}
    turn.ticket.merge_extra(append_to_lists={READING_OVERRULES_KEY: [entry]})


def _dropped_rule_line(turn: Task) -> str:
    try:
        rule = drop_captured_rule([turn.pk])
    except ActionRefusedError:
        return ""
    return _DROPPED_RULE_LINE.format(rule=rule.pk)


def coordinator_refusal(result: Mapping[str, object], phase: str) -> str:
    """What a finished coordinating turn is told once; the recorder never reads it, so it can never lose the reply."""
    if not is_coordinating(phase):
        return ""
    answer = result.get("answer")
    if reason := no_reply_reason(answer):
        problem = _no_reply_problem(result, reason)
        return _REFUSAL_HEAD + problem if problem else ""
    asks_on_a_card = result.get("needs_user_input") is True and QuestionCard.from_envelope(result) is not None
    if blocks_actions(answer) and not asks_on_a_card:
        return _REFUSAL_HEAD + "your reading is unclear or not sure: ask your one question on a card and take no action"
    if problems := check(answer_text(answer)):
        return _REFUSAL_HEAD + "; ".join(problems)
    return ""


def _no_reply_problem(result: Mapping[str, object], reason: str) -> str:
    if answer_text(result.get("answer")):
        return "return either a reply `text` or `no_reply`, never both"
    if result.get("actions") or result.get("needs_user_input") is True:
        return "a turn that acts or asks replies with what it did, so drop `no_reply`"
    if len(reason.splitlines()) > 1:
        return "`no_reply` gives its reason on one line"
    return ""


def repaired_reply(text: str, *, channel: str = "") -> str:
    """*text* with each reference that names one stored item linked, then the remaining shorthand dropped.

    The code's own lines are kept whole: their rule number is the one the admin names back. The dashboard shows code
    as code, so an answer there keeps every word its author wrote.
    """
    read = (lambda line: line) if on_dashboard(channel) else without_internal_shorthand
    return "".join(
        line if line.startswith(_OWN_LINES) else read(slack_link_unique_refs(line))
        for line in text.splitlines(keepends=True)
    )


def fit_reply(text: str, task: Task, phase: str, tail: Sequence[str] = ()) -> str:
    """*text* and the code's own *tail* lines, cut to the contract with a pointer to the file that holds all of it."""
    tail = [line for line in tail if line]
    whole = "\n".join([text, *tail])
    if not is_coordinating(phase or task.phase) or not contract_problem(whole):
        return whole
    path = coordinator_workdir() / "answers" / f"{task.pk}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    after = [_FULL_TEXT.format(path=path), *tail]
    room = MAX_CHARS - sum(len(line) + 1 for line in after)
    head = "\n".join(text.strip().splitlines()[: max(MAX_LINES - len(after), 1)])[: max(room, 0)]
    return "\n".join([head, *after]) if head else "\n".join(after)
