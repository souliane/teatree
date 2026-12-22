"""The owner question as a short card: what is stored, the one text it is shown as, and the checks on both."""

import dataclasses
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, TypedDict

from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.card_option import (
    CardOption,
    OptionDict,
    allowed_gate_problems,
    owner_step_problems,
    with_permission_shown,
)
from teatree.core.modelkit.owner_action import ActionRequest, read_action
from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS, AdminDecision, owner_decision
from teatree.core.modelkit.slack_emoji import blank_emoji_codes

if TYPE_CHECKING:
    from teatree.core.modelkit.card_subject import CardSubject, SubjectEvidence

logger = logging.getLogger(__name__)

MAX_WORDS = 120
MAX_QUESTION_CHARS = 160
MAX_CARD_TITLE_CHARS = 80
MAX_SENTENCE_CHARS = 200
MAX_LABEL_CHARS = 40
MAX_CONSEQUENCE_CHARS = 160
MAX_CHECKED_FACTS = 4
MAX_EXHIBIT_CHARS = 12_000
MIN_OPTIONS = 2
SLACK_SECTION_CHARS = 3000
QUOTE_PREFIX = "> "
#: Slack refuses a message of more than 50 blocks and the quote is posted in sections, so it keeps to ten of them.
MAX_QUOTED_CHARS = 10 * SLACK_SECTION_CHARS
MAX_OPTIONS = 4
_LINK_FIELDS = 2

#: The one line a card the composer acted on leaves for the poster to send: the composer decides, the poster speaks.
ACTED_NOTICE_KEY = "acted_notice"
REPLY_LINE_WITHOUT_OPTIONS = "Reply here with your decision in your own words; that closes this card."

_REF_LINE = re.compile(r"^(?:<@[\w-]+> )?ref: question \d+(?: \u00b7 .*)?$", re.MULTILINE)
_WORD = re.compile(r"[^\W_]+")
_ABBREVIATION = re.compile(r"\b(?:e\.g|i\.e|etc|vs)\.", re.IGNORECASE)
_SENTENCE_BREAK = re.compile(r"[.!?][\"')\]]*\s+\S")
#: Factory words an admin cannot read: refused in what the factory words, never in a quote of someone's words.
JARGON_WORDS = ("rework",)
JARGON_RULE = " ".join(
    f'Never write "{word}" or a word formed from it: say in plain words what happens instead.' for word in JARGON_WORDS
)
RECORD_JARGON_WORDS = (*JARGON_WORDS, "recovery", "park", "rubric", "sweep", "blocker", "task", "attempt")
_JARGON: dict[tuple[str, ...], re.Pattern[str]] = {
    words: re.compile(rf"\b(?:{'|'.join(words)})\w*", re.IGNORECASE) for words in (JARGON_WORDS, RECORD_JARGON_WORDS)
}
_RULES_FILE = re.compile(r"\b(?:rules?[- ]file|rules?[- ]skill|rules\.md|skills/rules)\b", re.IGNORECASE)
LABELLED_LINK = re.compile(r"<https?://[^\s|>]+\|([^>]*)>")
URL = re.compile(r"<https?://[^\s>]+>|https?://\S+")
#: The characters Slack reads as the edge of a link, a mention or a link's words.
SLACK_MARKUP = re.compile(r"[<>|]")
_SEGMENT = r"[\w.~-]"
_REFERENCE_WORDS = (
    r"(?:tickets?|issues?|pr|pull request|mr|merge request|tasks?|questions?|rows?|directives?|rules?|todo)"
)

#: Pattern rules, no name lists: each matches a SHAPE an owner cannot read, and a match is blanked before the next rule.
_INTERNAL_ID_PATTERNS = (
    re.compile(rf"\b{_REFERENCE_WORDS}(?:\s+|:)[#!]?\d+\b", re.IGNORECASE),
    re.compile(r"(?<![\w&])[#!]\d+\b"),
    re.compile(r"(?<![\d,])\d{3,}(?:\s*[,/]\s*\d{3,})+(?!\d)"),
)
_FILE_PATH_PATTERNS = (
    re.compile(rf"(?<!\w)~/{_SEGMENT}*(?:/{_SEGMENT}+)*"),
    re.compile(rf"(?<![\w/])\./{_SEGMENT}+(?:/{_SEGMENT}+)*"),
    re.compile(rf"\b(?:src|tests)/{_SEGMENT}+(?:/{_SEGMENT}+)*"),
    re.compile(rf"(?<![\w/<>:.~-])/{_SEGMENT}+(?:/{_SEGMENT}+)*"),
    re.compile(rf"(?<![\w/.~-])(?:{_SEGMENT}*[A-Za-z]{_SEGMENT}*/){{2,}}{_SEGMENT}+"),
    re.compile(r"\b[\w-]+\.(?:py|toml|json|ya?ml|md|sh|sqlite3)\b"),
    re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){2,}\b"),
)
_INTERNAL_CODE_PATTERNS = (
    re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b"),
    re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b"),
    re.compile(r"(?<![\w-])--[A-Za-z][\w-]*"),
    re.compile(r"\b\w+=[^\s,;]+"),
    re.compile(r"\b\d+x\b"),
)
_SHORTHAND_PATTERNS = (
    re.compile(r"`[^`]*`"),
    *_INTERNAL_ID_PATTERNS,
    *_FILE_PATH_PATTERNS,
    *_INTERNAL_CODE_PATTERNS,
    re.compile(r"\bdeferred\b", re.IGNORECASE),
)


def _shown_command(action: ActionRequest | None, command: str) -> str:
    """The exact command a card is about, whole on one line: a gate-exception action's, else the card's own."""
    from teatree.core.modelkit.plain_sentence import shown_title

    scope = action.get("scope") if action is not None else None
    excerpt = scope.get("excerpt") if isinstance(scope, Mapping) else None
    text = str(excerpt or command)
    return shown_title(text.replace("`", "'")) if text else ""


def _stored_links(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, list):
        return ()
    pairs = (item for item in raw if isinstance(item, list | tuple) and len(item) == _LINK_FIELDS)
    return tuple((str(label), str(url)) for label, url in pairs)


def word_count(text: str) -> int:
    """Runs of letters or digits in *text* as read: a labelled link is its label, a bare URL one word, no footer."""
    read = URL.sub(" link ", LABELLED_LINK.sub(r" \1 ", _REF_LINE.sub("", text)))
    return len(_WORD.findall(read))


def _blank_urls(text: str) -> str:
    """*text* with every URL replaced by spaces of the same length, a labelled link keeping its label."""

    def keep_label(match: re.Match[str]) -> str:
        label = match.group(1)
        return " " * (len(match.group(0)) - len(label) - 1) + label + " "

    return URL.sub(lambda match: " " * len(match.group(0)), LABELLED_LINK.sub(keep_label, text))


def internal_shorthand(text: str) -> list[str]:
    """The tokens in *text* an owner reads as internal shorthand, in reading order."""
    return _shorthand_tokens(text, _SHORTHAND_PATTERNS)


def _shorthand_tokens(text: str, patterns: tuple[re.Pattern[str], ...]) -> list[str]:
    working = blank_emoji_codes(_blank_urls(text))
    found: list[tuple[int, str]] = []
    for pattern in patterns:
        found.extend((match.start(), match.group(0)) for match in pattern.finditer(working))
        working = pattern.sub(lambda match: " " * len(match.group(0)), working)
    return [token for _start, token in sorted(found)]


def safe_card_title(title: str, fallback: str) -> str:
    """*title* on one line, in full; *fallback* when it is empty, reads as shorthand or carries Slack markup."""
    candidate = " ".join(title.split())
    if not candidate or internal_shorthand(candidate) or SLACK_MARKUP.search(candidate):
        return fallback
    return candidate


def counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


class CardEvidence(TypedDict):
    """What a card stores in a row's ``evidence``."""

    decision: str
    checked: list[str]
    blocker: str
    why: str
    quoted: NotRequired[str]
    subject: NotRequired[str]
    about: NotRequired["SubjectEvidence"]
    if_unanswered: NotRequired[str]
    repeat_key: NotRequired[str]
    material: NotRequired[dict[str, str]]
    action: NotRequired[ActionRequest]
    links: NotRequired[list[list[str]]]
    command: NotRequired[str]
    exhibit: NotRequired[str]
    allows_gate: NotRequired[str]


def match_action_option(options_json: str, answer: str) -> CardOption | None:
    options = CardOption.parse_all(options_json)
    if CardOption.recommendation(options).choice is None:
        return None
    normalized = " ".join(option_label(answer).casefold().split())
    for option in options:
        if normalized == " ".join(option.label.casefold().split()):
            return option
    return None


@dataclass(frozen=True, slots=True)
class CardView:
    """What the owner is shown; ``ref`` is the row id the reply and the footer name."""

    question: str
    why: str
    options: tuple[CardOption, ...]
    quoted: str
    ref: int
    action: bool = False
    about: str = ""
    if_unanswered: str = ""
    #: The card kind in a few words, the exact command it is about and its other links.
    kind: str = ""
    command: str = ""
    #: The step, round, task and reason of the work the card is about, one line; empty only on a probe view.
    step: str = ""
    links: tuple[tuple[str, str], ...] = ()
    checked: tuple[str, ...] = ()

    def ref_line(self) -> str:
        """The card's first line: its ref and its kind in a few words."""
        return f"ref: question {self.ref}" + (f" \u00b7 {self.kind}" if self.kind else "")

    def links_line(self) -> str:
        """The clickable references the card knows, each named in words; empty when it knows none."""
        shown = " \u00b7 ".join(f"<{url}|{label}>" for label, url in self.links if label and url)
        return f"Links: {shown}" if shown else ""

    def head_lines(self) -> list[str]:
        """What a card opens with: its ref, its subject as a link, its step, the exact command it is about."""
        lines = [self.ref_line(), *([self.about] if self.about else []), *([self.step] if self.step else [])]
        return [*lines, *([f"Command: `{self.command}`"] if self.command else [])]

    def limited_words(self) -> str:
        """What the word limit measures: the why, the checked facts and the step have their own limits."""
        return plain_text(dataclasses.replace(self, quoted="", command="", why="", checked=(), step=""))

    def wording_problems(self) -> list[str]:
        """What is wrong only with how this view says it: shorthand, too many words."""
        too_long = (
            f"the consequence of option {option.label!r} is over {MAX_CONSEQUENCE_CHARS} characters"
            for option in self.options
            if len(option.description) > MAX_CONSEQUENCE_CHARS
        )
        return [*_view_shorthand_problems(self), *filter(None, [word_limit_problem(self.limited_words())]), *too_long]

    def content_problems(self) -> list[str]:
        """What is wrong with what this view offers, however it is said: a step left to the owner, a bad option set."""
        option_texts = (_blank_urls(text) for option in self.options for text in (option.label, option.description))
        return [*owner_step_problems(option_texts), *_option_problems(self.options)]

    def checked_lines(self) -> list[str]:
        return ["What I checked:", *(f"- {fact}" for fact in self.checked)] if self.checked else []


def option_row(option: CardOption) -> str:
    """The one line an option renders as: its label, the recommended mark, then what it does."""
    row = f"*{option.label}*" + (" (recommended)" if option.recommended else "")
    return f"{row}: {option.description}" if option.description else row


def layout(view: CardView, *, closing: str = "") -> list[list[str]]:
    """The blocks of lines a card is shown as; *closing* replaces the options once answered."""
    blocks = [view.head_lines(), [view.question, view.why] if view.why else [view.question]]
    if view.quoted:
        blocks.append([f"{QUOTE_PREFIX}{view.quoted}"])
    if view.checked:
        blocks.append(view.checked_lines())
    if closing:
        return [*blocks, [closing]]
    if view.options:
        blocks.append([option_row(option) for option in view.options])
    silence = [f"If you do not answer: {view.if_unanswered}"] if view.if_unanswered else []
    links = [line] if (line := view.links_line()) else []
    tail = [*silence, *links, *([] if view.options else [REPLY_LINE_WITHOUT_OPTIONS])]
    return [*blocks, tail] if tail else blocks


def plain_text(view: CardView, *, closing: str = "") -> str:
    """THE text of a card: record time and send time both measure this string."""
    return "\n\n".join("\n".join(lines) for lines in layout(view, closing=closing))


def word_limit_problem(text: str) -> str:
    """Why *text* is too long for a card, or ``""`` when it is at most :data:`MAX_WORDS` words."""
    words = word_count(text)
    return f"the card is {words} words; at most {MAX_WORDS}" if words > MAX_WORDS else ""


def _shorthand_problems(where: str, text: str) -> list[str]:
    tokens = internal_shorthand(text)
    return [f"{where} carries internal shorthand ({', '.join(tokens)}); say it in plain words"] if tokens else []


def _subject_code_problems(title: str) -> list[str]:
    """Internal codes in a subject title; a box ticket's own number stays, since its title says it is a ticket."""
    tokens = _shorthand_tokens(title, _INTERNAL_CODE_PATTERNS)
    return [f"the subject carries internal shorthand ({', '.join(tokens)}); say it in plain words"] if tokens else []


def _option_problems(options: tuple[CardOption, ...]) -> list[str]:
    problems: list[str] = []
    if len(options) not in {0, *range(MIN_OPTIONS, MAX_OPTIONS + 1)}:
        noun = "option" if len(options) == 1 else "options"
        problems.append(f"{len(options)} {noun}; a card has none, or {MIN_OPTIONS} to {MAX_OPTIONS}")
    labels = [option.label.strip().casefold() for option in options]
    if "" in labels:
        problems.append("an option has a blank label")
    if len(set(labels)) != len(labels):
        problems.append("two options share a label (duplicate label)")
    problems += [
        f"option label {option.label[:20]!r}... is over {MAX_LABEL_CHARS} characters"
        for option in options
        if len(option.label) > MAX_LABEL_CHARS
    ]
    recommendation = CardOption.recommendation(options)
    if recommendation.conflicting:
        problems.append("more than one option is marked recommended")
    elif recommendation.option is not None and options[0] != recommendation.option:
        problems.append("the recommended option must come first")
    return problems


_QUOTED = "the quoted text"


def _shown_texts(view: CardView) -> list[tuple[str, str]]:
    shown = [("the question", view.question), ("the why sentence", view.why), (_QUOTED, view.quoted)]
    shown.append(("the silence line", view.if_unanswered))
    for option in view.options:
        shown += [(f"option {option.label!r} label", option.label), (f"option {option.label!r}", option.description)]
    return shown


def _view_shorthand_problems(view: CardView) -> list[str]:
    """Shorthand in what the factory worded on *view*; a quote keeps the words of whoever said it."""
    texts = [(where, text) for where, text in _shown_texts(view) if where != _QUOTED]
    return [problem for where, text in texts for problem in _shorthand_problems(where, text)]


def _jargon_problems(view: CardView, words: tuple[str, ...], facts: tuple[str, ...] = ()) -> list[str]:
    """The factory words in what the factory itself worded on *view*; a quote keeps the words of whoever said it."""
    return [
        f"{where} uses the factory word {found!r}; say it in plain words"
        for where, text in [*_shown_texts(view), *(("a checked fact", fact) for fact in facts)]
        if where != _QUOTED and (found := QuestionCard.factory_jargon(text, words))
    ]


def shown_problems(view: CardView) -> list[str]:
    """What is wrong with *view* as the owner will read it: shorthand anywhere, too many words, a bad option set."""
    return [*view.wording_problems(), *view.content_problems()]


def _fact_problems(fact: str) -> list[str]:
    return [
        *([] if fact.strip() else ["a checked fact is required"]),
        *_sentence_problems("a checked fact", fact, limit=MAX_SENTENCE_CHARS),
        *_shorthand_problems("a checked fact", fact),
    ]


def checked_fact_problems(fact: str) -> list[str]:
    """Why *fact* may not be shown as one of a card's checked facts, its banned words included; empty when it may."""
    banned = _JARGON[JARGON_WORDS].search(_blank_urls(fact))
    return [*_fact_problems(fact), *([f"a checked fact says {banned.group(0)!r}"] if banned else [])]


def _sentence_problems(name: str, text: str, *, limit: int, ends_with: str = "") -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    problems = []
    if (read := len(LABELLED_LINK.sub(r"\1", clean))) > limit:
        problems.append(f"{name} is {read} characters; at most {limit}")
    if ends_with and not clean.endswith(ends_with):
        problems.append(f'{name} must end in "{ends_with}"')
    if "\n" in clean or _SENTENCE_BREAK.search(_ABBREVIATION.sub("x", clean)):
        problems.append(f"{name} must be one sentence on one line")
    return problems


@dataclass(frozen=True, slots=True)
class QuestionCard:
    """An owner question: the decision it asks for, what was checked, what blocks, and what the owner sees besides it.

    ``checked`` is shown on the card, so an admin sees what the factory looked at before asking; ``decision`` and
    ``blocker`` are stored and read by operators.
    ``exhibit`` is the exact text the owner decides on: it is sent beside the card, never counted in its words.
    ``repeat_key`` names the decision across cards (the same ticket and the same kind of stop), and ``material``
    the facts that would make an earlier answer stale: a card carrying both is settled by the owner's earlier
    answer to the same key while those facts are unchanged, whatever its wording.
    """

    decision: AdminDecision
    checked: tuple[str, ...]
    blocker: str
    why: str
    options: tuple[CardOption, ...] = ()
    quoted: str = ""
    subject: str = ""
    action: ActionRequest | None = None
    repeat_key: str = ""
    material: tuple[tuple[str, str], ...] = ()
    about: "CardSubject | None" = None
    if_unanswered: str = ""
    #: Clickable references the card knows besides its subject, each ``(label in words, url)``: Notion, Slack, ...
    links: tuple[tuple[str, str], ...] = ()
    command: str = ""
    exhibit: str = ""
    allows_gate: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "checked", tuple(self.checked))
        object.__setattr__(self, "material", tuple((str(k), str(v)) for k, v in self.material))
        object.__setattr__(self, "options", with_permission_shown(self.options, self.allows_gate, self.about))

    def view(self, question: str, *, ref: int = 0) -> CardView:
        return CardView(
            question.strip(),
            self.why.strip(),
            self.options,
            self.quoted.strip(),
            ref,
            self.action is not None,
            about=self.about.link() if self.about is not None else "",
            if_unanswered=self.if_unanswered.strip(),
            command=_shown_command(self.action, self.command),
            links=self.links,
            checked=self.checked,
        )

    @staticmethod
    def factory_jargon(text: str, words: tuple[str, ...] = JARGON_WORDS) -> str:
        """The first factory word an admin cannot read in *text*, outside its links; empty when there is none."""
        found = _JARGON[words].search(_blank_urls(text))
        return found.group(0) if found else ""

    def subject_key(self) -> str:
        """What the card is about, as two cards are compared: its subject, else its subject link, else its title."""
        if self.subject:
            return self.subject
        return (self.about.url or self.about.title) if self.about is not None else ""

    def names_rules_file(self, question: str) -> bool:
        return bool(_RULES_FILE.search(question) or _RULES_FILE.search(self.subject))

    def problems(self, question: str, *, jargon: tuple[str, ...] = ()) -> list[str]:
        """Every reason this card may not be sent; *jargon* also refuses its words in the facts a caller promoted."""
        return [*self.wording_problems(question, jargon=jargon), *self.content_problems(question)]

    def wording_problems(self, question: str, *, jargon: tuple[str, ...] = ()) -> list[str]:
        """What is wrong only with how this card says it: the card is worded again, and never kept from its person."""
        view = self.view(question)
        words = _jargon_problems(view, jargon, view.checked) if jargon else _jargon_problems(view, JARGON_WORDS)
        problems = [*view.wording_problems(), *words]
        if self.about is not None:
            problems += _subject_code_problems(self.about.title)
        problems += _sentence_problems("the silence line", self.if_unanswered, limit=MAX_SENTENCE_CHARS)
        problems += _sentence_problems("the question", question, limit=MAX_QUESTION_CHARS, ends_with="?")
        problems += _sentence_problems("the why sentence", self.why, limit=MAX_SENTENCE_CHARS)
        for fact in filter(str.strip, self.checked):
            problems += _fact_problems(fact)
        problems += _sentence_problems("the blocker", self.blocker, limit=MAX_SENTENCE_CHARS)
        problems += _shorthand_problems("the blocker", self.blocker)
        return [*problems, *(["the quoted text must be one line"] if "\n" in self.quoted.strip() else [])]

    def content_problems(self, question: str) -> list[str]:
        """What this card lacks or may not ask, however it is worded."""
        problems = self.view(question).content_problems()
        if self.about is not None:
            problems += self.about.problems()
        if self.decision not in ADMIN_RAISABLE_DECISIONS:
            problems.append(
                f"{self.decision} cannot be raised to the owner; choose from {', '.join(ADMIN_RAISABLE_DECISIONS)}"
            )
        problems += allowed_gate_problems(self.allows_gate, self.about, self.options)
        if self.names_rules_file(question) and not self.quoted.strip():
            problems.append("the proposed text of a rules-file change is required on the card")
        said = [("the question", question), ("the why sentence", self.why), ("the blocker", self.blocker)]
        said += [("a checked fact", fact) for fact in self.checked]
        problems += [f"{name} is required" for name, text in said if not text.strip()]
        if not 1 <= len(self.checked) <= MAX_CHECKED_FACTS:
            problems.append(f"{len(self.checked)} checked facts; give 1 to {MAX_CHECKED_FACTS}")
        problems += self._carried_text_problems()
        if self.options and CardOption.recommendation(self.options).missing:
            problems.append("mark exactly one option as recommended, and list it first")
        problems += [f"option {o.label!r} needs a consequence" for o in self.options if not o.description.strip()]
        return problems

    def _carried_text_problems(self) -> list[str]:
        limits = (("the quoted text", self.quoted, MAX_QUOTED_CHARS), ("the exhibit", self.exhibit, MAX_EXHIBIT_CHARS))
        return [f"{name} is {len(text)} characters; at most {cap}" for name, text, cap in limits if len(text) > cap]

    def only_too_long(self, question: str) -> bool:
        """Whether the one thing wrong with this card is that it is shown in more than :data:`MAX_WORDS` words."""
        too_long = word_limit_problem(self.view(question).limited_words())
        return bool(too_long) and self.problems(question) == [too_long]

    def quote_problems(self, question: str, text: str) -> list[str]:
        """What would be wrong with this card if *text* were quoted on it."""
        return dataclasses.replace(self, quoted=" ".join(text.split())).problems(question)

    def with_quote(self, question: str, text: str) -> "QuestionCard":
        """This card with *text* quoted on one line, or unchanged (and logged) when the quote would break a check."""
        if not text.strip():
            return self
        if problems := self.quote_problems(question, text):
            logger.warning("owner question %r: quoted text left off: %s", question[:60], "; ".join(problems))
            return self
        return dataclasses.replace(self, quoted=" ".join(text.split()))

    def to_evidence(self) -> CardEvidence:
        evidence = CardEvidence(
            decision=self.decision.value, checked=list(self.checked), blocker=self.blocker, why=self.why
        )
        if self.quoted:
            evidence["quoted"] = self.quoted
        if self.subject:
            evidence["subject"] = self.subject
        if self.about is not None:
            evidence["about"] = self.about.to_evidence()
        if self.if_unanswered:
            evidence["if_unanswered"] = self.if_unanswered
        if self.repeat_key:
            evidence["repeat_key"] = self.repeat_key
        if self.material:
            evidence["material"] = dict(self.material)
        if self.action is not None:
            evidence["action"] = self.action
        return self._with_references(evidence)

    def _with_references(self, evidence: CardEvidence) -> CardEvidence:
        if self.links:
            evidence["links"] = [[label, url] for label, url in self.links]
        if self.command:
            evidence["command"] = self.command
        if self.exhibit:
            evidence["exhibit"] = self.exhibit
        if self.allows_gate:
            evidence["allows_gate"] = self.allows_gate
        return evidence

    def option_dicts(self) -> list[OptionDict]:
        return [option.as_dict() for option in self.options]

    def options_json(self) -> str:
        return json.dumps(self.option_dicts()) if self.options else ""

    @classmethod
    def from_row(cls, evidence: Mapping[str, object], options_json: str) -> "QuestionCard | None":
        """The card a row was recorded with, or ``None`` for a row recorded before cards (no why sentence)."""
        from teatree.core.modelkit.card_subject import CardSubject

        decision = owner_decision(evidence.get("decision"))
        checked = evidence.get("checked")
        if decision is None or "why" not in evidence or not isinstance(checked, list):
            return None
        return cls(
            decision=decision,
            checked=tuple(map(str, checked)),
            blocker=str(evidence.get("blocker", "")),
            why=str(evidence["why"]),
            options=CardOption.parse_all(options_json),
            quoted=str(evidence.get("quoted", "")),
            subject=str(evidence.get("subject", "")),
            action=read_action(evidence),
            repeat_key=str(evidence.get("repeat_key", "")),
            material=tuple(material.items()) if isinstance(material := evidence.get("material"), dict) else (),
            about=CardSubject.from_evidence(evidence.get("about")),
            if_unanswered=str(evidence.get("if_unanswered", "")),
            links=_stored_links(evidence.get("links")),
            command=str(evidence.get("command", "")),
            exhibit=str(evidence.get("exhibit", "")),
            allows_gate=str(evidence.get("allows_gate", "")),
        )

    @classmethod
    def from_envelope(cls, result: Mapping[str, object]) -> "QuestionCard | None":
        """The card an agent's owner-stop envelope carries — ``None`` unless it names an owner decision.

        A missing or mistyped key leaves an empty field, so :meth:`problems` names the gap and the stop is not lost.
        """
        decision = owner_decision(result.get("user_input_kind"))
        if decision is None:
            return None
        checked, card = result.get("user_input_checked"), result.get("user_input_card")
        fields = card if isinstance(card, Mapping) else {}
        options = fields.get("options")
        return cls(
            decision=decision,
            checked=tuple(map(str, checked)) if isinstance(checked, list) else (),
            blocker=str(fields.get("blocker", "")),
            why=str(fields.get("why", "")),
            quoted=" ".join(str(fields.get("proposed_text", "")).split()),
            options=tuple(option for item in options if (option := CardOption.from_raw(item)))
            if isinstance(options, list)
            else (),
        )
