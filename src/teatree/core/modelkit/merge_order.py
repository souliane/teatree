"""Whether a message orders a merge request posted on, approved or merged, and what it names."""

import re
from dataclasses import dataclass
from enum import StrEnum

#: A merge request, or the ticket whose merge requests they mean to order as a whole.
_URL = r"https?://[^\s<>|]+/(?:-/(?:merge_requests|issues|work_items)|pull|issues)/\d+"
_REF = rf"(?:<?{_URL}[^\s>]*>?|!\d+)"
_NOUN = r"(?:(?:the|this|that)\s+)?(?:mr|merge request|pr)\b"
_PRONOUN = r"(?:it|this|that)\b"
_FILLER = r"(?:(?:yes|yep|yeah|ok|okay|sure|please|pls|go ahead(?:\s+and)?|i order(?:\s+you)?(?:\s+to)?)\b[\s,.:!-]*)*"
_ON_MY_BEHALF = r"(?:\s+on\s+my\s+behalf)?"
_ORDER = re.compile(
    rf"^\W*?{_FILLER}(?P<verb>approve|merge)\b{_ON_MY_BEHALF}(?P<both>\s+and\s+merge\b)?{_ON_MY_BEHALF}"
    rf"(?:\s+(?:(?P<refs>{_REF}(?:\s*(?:,|and|&)\s*{_REF})*)|(?P<noun>{_NOUN})|(?P<pronoun>{_PRONOUN})))?"
    r"(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
#: A refusal, a doubt, a question or a condition: the message orders nothing now.
_NOT_NOW = re.compile(
    r"\b(?:no|not|never|don'?t|stop|cancel|declined?|hold|wait|but|after|once|when|if|unless|until)\b|\?", re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class MergeOrder:
    """The links (merge request or ticket) or numbers an order names; neither means what its thread is about."""

    urls: tuple[str, ...] = ()
    iids: tuple[int, ...] = ()


def _names_its_object(found: re.Match[str]) -> bool:
    if found["refs"] or found["noun"]:
        return True
    merges = found["verb"].casefold() == "merge" or bool(found["both"]) or "merge" in found["rest"].casefold()
    if found["pronoun"]:
        return merges
    # No object at all: only "approve and merge", which names both acts, and nothing but a polite tail after it.
    return (
        bool(found["both"]) and re.fullmatch(r"[\W]*(?:(?:now|please|pls|immediately)\W*)*", found["rest"]) is not None
    )


def merge_order(text: str) -> MergeOrder | None:
    stripped = text.strip()
    found = _ORDER.match(stripped)
    if found is None or _NOT_NOW.search(stripped) or not _names_its_object(found):
        return None
    return named_links(found["refs"] or "")


def named_links(refs: str) -> MergeOrder:
    """The merge request or ticket links and the ``!n`` numbers in *refs*, in order."""
    urls: list[str] = []
    iids: list[int] = []
    for ref in re.findall(_REF, refs, re.IGNORECASE):
        if link := re.search(_URL, ref, re.IGNORECASE):
            urls.append(link[0])
        else:
            iids.append(int(ref.removeprefix("!")))
    return MergeOrder(urls=tuple(urls), iids=tuple(iids))


class Act(StrEnum):
    """What an order to act in its writer's name asks for, spelled as the on-behalf action it authorizes."""

    POST = "post_comment"
    APPROVE = "approve"
    MERGE = "merge"


_IN_MY_NAME = re.compile(r"\b(?:on\s+my\s+behalf|in\s+my\s+name|as\s+me)\b", re.IGNORECASE)
_LEADING_ACT = re.compile(rf"^\W*?{_FILLER}(?:post|comment|reply|approve|merge)\b", re.IGNORECASE)
_MAKE_SURE = re.compile(rf"^\W*?{_FILLER}make\s+sure\b", re.IGNORECASE)
_URGENT = r"(?:\s+(?:now|today|fast|quickly|asap|please|pls|on\s+my\s+behalf|in\s+my\s+name|as\s+me))*"
#: "make sure !12 is posted": being posted is what is said of the object, and nothing but urgency follows it.
_MAKE_SURE_POSTED = re.compile(
    rf"^\W*?{_FILLER}make\s+sure\s+(?P<object>.+?)\s+(?:is|are|gets?)\s+posted"
    rf"(?:\s+(?:on|to|in)\s+(?P<target>{_REF}|\d{{2,}}))?{_URGENT}\W*$",
    re.IGNORECASE | re.DOTALL,
)
_NEGATED = re.compile(r"\b(?:not|no|nothing|never|don'?t|doesn'?t|isn'?t)\b", re.IGNORECASE)
#: A clause ends at punctuation followed by a space, so a verb someone else is the subject of is never their act.
_CLAUSE_BREAK = re.compile(r"[,;.!]\s+|\s+-\s+")
_ACTS = (
    (Act.POST, re.compile(r"\b(?:post(?:ed)?|comment(?:ed)?|repl(?:y|ied)|findings?)\b", re.IGNORECASE)),
    (Act.APPROVE, re.compile(r"\bapprove\b", re.IGNORECASE)),
    (Act.MERGE, re.compile(r"\bmerge\b", re.IGNORECASE)),
)


#: A request addressed to the factory: an imperative, or asking for a review as a thing to be given.
_REVIEW_ASK = re.compile(
    r"^\W*(?:you\s+)?(?:please\s+)?(?:re-?)?review\b"
    r"|^\W*(?:please\s+)?(?:do|give me)\s+(?:a|an)\s+(?:\w+\s+){0,2}review\b"
    r"|^\W*I\s+(?:want|need)\s+(?:a|an)\s+(?:\w+\s+){0,2}review\b",
    re.IGNORECASE,
)
_POLITE_REQUEST = re.compile(r"^(?:can|could|would)\s+you\s+", re.IGNORECASE)
_REVIEW_LINK = re.compile(r"<https?://[^<>]+>|https?://[^\s<>|]+?(?=[,;.!?]?(?:\s|$))", re.IGNORECASE)
#: What an admin's request for a review orders; the one place that decides whether it may approve too.
REVIEW_REQUEST_ACTS = frozenset({"post_comment", "approve"})


def review_clauses(text: str, *, allow_polite_questions: bool = False) -> tuple[str, ...]:
    """The affirmative clauses ordering a review, with their original references."""
    masked = _REVIEW_LINK.sub(lambda match: "x" * len(match[0]), text)
    starts = [0]
    ends: list[int] = []
    for boundary in _CLAUSE_BREAK.finditer(masked):
        ends.append(boundary.start())
        starts.append(boundary.end())
    ends.append(len(text))
    return tuple(
        text[start:end].strip()
        for start, end in zip(starts, ends, strict=True)
        if _orders_a_review(masked[start:end].strip(), allow_polite_questions=allow_polite_questions)
    )


def _orders_a_review(words: str, *, allow_polite_questions: bool) -> bool:
    if allow_polite_questions and (prefix := _POLITE_REQUEST.match(words)):
        words = words[prefix.end() :].removesuffix("?")
    return bool(_REVIEW_ASK.search(words)) and not _NOT_NOW.search(words)


@dataclass(frozen=True, slots=True)
class OnBehalfOrder:
    """The acts an order asks for in its writer's name, and the merge requests or tickets its own words name."""

    acts: frozenset[Act]
    named: MergeOrder = MergeOrder()


def on_behalf_order(text: str) -> OnBehalfOrder | None:
    """An order to post, approve or merge in its writer's name: said so, or opening with the act and naming its object.

    Its acts are the ones of the clause that says so. A refusal, a doubt, a question or a condition orders nothing now,
    exactly as for :func:`merge_order`.
    """
    stripped = text.strip()
    if "?" in stripped:
        return None
    if clauses := review_clauses(stripped):
        return OnBehalfOrder(frozenset(Act(act) for act in REVIEW_REQUEST_ACTS), named_links(" ".join(clauses)))
    if not stripped or _NOT_NOW.search(stripped):
        return None
    named = named_links(stripped)
    if _MAKE_SURE.match(stripped):
        posted = _orders_it_posted(stripped) is not None and bool(named.urls or named.iids)
        return OnBehalfOrder(frozenset({Act.POST}), named) if posted else None
    clauses = _CLAUSE_BREAK.split(stripped)
    ordered = next((clause for clause in clauses if _IN_MY_NAME.search(clause)), "")
    if not ordered and _LEADING_ACT.match(stripped) and (named.urls or named.iids):
        ordered = clauses[0]
    acts = frozenset(act for act, said in _ACTS if said.search(ordered))
    return OnBehalfOrder(acts, named) if acts else None


_BARE_NUMBER = re.compile(r"(?<![\w/!#.:-])(\d{2,})(?![\w/.:-])")


def _orders_it_posted(text: str) -> re.Match[str] | None:
    """The one "make sure" form that orders a post: its object is posted, with no doubt, condition or negation."""
    found = _MAKE_SURE_POSTED.match(text)
    if found is None or "?" in text or _NOT_NOW.search(text) or _NEGATED.search(found["object"]):
        return None
    return found


def bare_post_numbers(text: str) -> tuple[int, ...]:
    """The bare numbers a "make sure … is posted" order names, when it names no merge request by link or ``!n``."""
    stripped = text.strip()
    named = named_links(stripped)
    if (found := _orders_it_posted(stripped)) is None or named.urls or named.iids:
        return ()
    said = f"{found['object']} {found['target'] or ''}"
    return tuple(dict.fromkeys(int(number) for number in _BARE_NUMBER.findall(said)))


_WITHDRAW = re.compile(r"\b(?:stop|cancel|revoke|withdraw|no longer)\b", re.IGNORECASE)


def revokes_order(text: str) -> bool:
    """Whether *text* withdraws its writer's standing orders to act in their name."""
    return bool(_IN_MY_NAME.search(text) and _WITHDRAW.search(text) and "?" not in text)
