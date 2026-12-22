"""Commit evidence in replies to review discussions."""

import re

from teatree.core.review.review_findings import strip_verbatim_blocks
from teatree.git_sha import is_commit_prefix

FIX_REPLY_FORMAT = "Fixed in <short sha>."
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;])[*_~`)}\]]*[ \t]+|\n+")
_HYPOTHETICAL = re.compile(r"\b(?:if|unless|whether|when|once|assuming|provided(?: that)?)[ \t]+", re.IGNORECASE)
_TIME_CLAUSE = re.compile(r"^(?:when|once|after)[ \t]+([^,]+),[ \t]*", re.IGNORECASE)
_PAST_TIME = re.compile(r"^(?!.*\b(?:is|are|be|will|would)\b).*\b(?:was|were|had|went|\w+ed)\b", re.IGNORECASE)
_FIRST_PERSON = re.compile(r"(?:i|we)\b", re.IGNORECASE)
_FIX_CLAIM = re.compile(
    r"(?:^|\b(?:i|we|it)(?:['\u2019]ve|[ \t]+(?:have|has))?[ \t]+"
    r"|\b(?:the|this|that)(?:[ \t]+(?!(?:can|could|may|might|must|shall|should|will|would|to|be|being|not)\b)"
    r"[\w-]+)+[ \t]+"
    r"|\b(?:is|are|was|were|has been|have been)[ \t]+)"
    r"(?:(?:already|now)[ \t]+)?(?:fixed|resolved|addressed)(?=[ \t.,:;!?*_~`)]|$)",
    re.IGNORECASE,
)
_REFERENCE_WORD = r"[^\s.,:;!?()\[\]{}]"
_REFERENCE_LINK = r"\b(?:in|by|with|at|and|or|see)[ \t]+"
_LINKED_REFERENCE = re.compile(_REFERENCE_LINK + rf"({_REFERENCE_WORD}+)", re.IGNORECASE)
_COMMIT_LABEL = re.compile(
    rf"(?:\bcommit[ \t]*:[ \t]*|(?:\([ \t]*|{_REFERENCE_LINK})commit[ \t]+)({_REFERENCE_WORD}*)"
    rf"|(?:^|[,;][ \t]*)commit[ \t]+({_REFERENCE_WORD}+)(?=[ \t]*(?:[,;.!?)]|$))",
    re.IGNORECASE,
)
_EVIDENCE_PHRASE = re.compile(
    r"\b(?:coverage|test|implementation|patch|change)\b(?:[ \t]+(?:is|are))?(?:[ \t]*:|[ \t]+(?:in|at|by|with)\b)",
    re.IGNORECASE,
)
_BARE_REFERENCE = re.compile(r"(?<![\w./#-])(`[0-9a-f]+`|[0-9a-f]+)(?![\w/#-]|\.\w)", re.IGNORECASE)
_ACKNOWLEDGEMENT = re.compile(
    r"(?:thanks(?: for [^,?]+)?|thank you(?: for [^,?]+)?|following(?: this(?: discussion)?)?"
    r"|ack(?:nowledged)?|noted|agreed|(?:looks|sounds) good(?: to me)?)",
    re.IGNORECASE,
)
_MARKDOWN_DECORATION = "*_~`"
_REPLY_DECORATION = _MARKDOWN_DECORATION + "()[]{}"


def reply_commit_refs(body: str) -> tuple[str, ...]:
    refs: list[str] = []
    for sentence in _SENTENCE_BREAK.split(strip_verbatim_blocks(body)):
        text = sentence.strip()
        if text.strip(_REPLY_DECORATION).rstrip().endswith("?"):
            continue
        assertion = _asserted_text(text)
        fix_claim = bool(_FIX_CLAIM.search(assertion.lstrip(_REPLY_DECORATION)))
        candidates = _sentence_commit_refs(assertion, fix_claim=fix_claim)
        if fix_claim and not candidates:
            candidates.append("")
        refs.extend(candidates)
    return tuple(dict.fromkeys(refs))


def has_review_feedback(body: str) -> bool:
    sentences = (part.strip(_REPLY_DECORATION + ".! \t") for part in _SENTENCE_BREAK.split(body))
    return any(sentence and not _ACKNOWLEDGEMENT.fullmatch(sentence) for sentence in sentences)


def _asserted_text(text: str) -> str:
    if intro := _TIME_CLAUSE.match(text):
        main = text[intro.end() :]
        if _PAST_TIME.match(intro[1]) or (_FIRST_PERSON.match(main) and _FIX_CLAIM.match(main)):
            text = main
    return _HYPOTHETICAL.split(text, maxsplit=1)[0]


def _sentence_commit_refs(text: str, *, fix_claim: bool) -> list[str]:
    refs = []
    for marked, plain in _COMMIT_LABEL.findall(text):
        ref = (marked or plain).strip(_REPLY_DECORATION)
        refs.append(ref if is_commit_prefix(ref, ref) else "")
    if fix_claim or _EVIDENCE_PHRASE.search(text):
        implicit = _LINKED_REFERENCE.findall(text)
        implicit.extend(
            word
            for word in _BARE_REFERENCE.findall(text)
            if word.startswith("`") or (not word.isdecimal() and any(map(str.isdigit, word)))
        )
        for word in implicit:
            ref = word.strip(_REPLY_DECORATION)
            if is_commit_prefix(ref, ref):
                refs.append(ref)
    return refs
