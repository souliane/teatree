"""The dream asks before it makes work: one digest card a day of its new lessons, and only an applied one is queued.

A lesson is applied only by its own gap key. A cluster already asked with the same text is not asked again; a cluster
whose text changed is asked on a new card.
"""

import hashlib
import re
from dataclasses import asdict, dataclass, replace

from django.utils import timezone

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import first_sentence, plain_words, shortened
from teatree.core.modelkit.question_card import (
    MAX_SENTENCE_CHARS,
    CardOption,
    QuestionCard,
    counted,
    match_action_option,
)
from teatree.core.modelkit.ticket_card_title import neutral_link_label, safe_ticket_card_title
from teatree.core.models import ConsolidatedMemory, PullRequest, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.dream_gap_ledger import pending_entries, umbrella_ticket
from teatree.core.models.ticket_number import derive_issue_number
from teatree.core.ref_render import render_ref
from teatree.loops.dream.must_fix import MUST_FIX_DESTINATION
from teatree.loops.dream.rule_texts import ADMIN_RULE_KEY, admin_rule_pointer
from teatree.loops.dream.umbrella_ledger import GapSpec, gap_title
from teatree.types import AdminCardKind

LESSONS_KEY = "dream_lessons"
UMBRELLA_KEY = "dream_umbrella"
MAX_LESSONS = 8
UMBRELLA_TITLE = "The dream lessons waiting for work"
_WEB_LINK = re.compile(r"^https?://\S+$")
APPLY, SKIP, EDIT = "apply", "skip", "edit"
_DOES = {
    APPLY: (
        "Puts each lesson on the waiting list of the dream umbrella; a later sweep folds it into an open issue, "
        "and nothing is built until that issue is worked."
    ),
    SKIP: "No work is made; the lessons stay in memory and are not asked again.",
    EDIT: (
        "You write the rule on the card; I queue a pointer to your card in their place "
        "and keep these lessons in memory only."
    ),
}
_CITED_ISSUE = re.compile(r"\b(?:ticket|issue)\s+(\d+)(?:\s*\(pk\s+(\d+)\))?|(?<![\w&])#(\d+)\b", re.IGNORECASE)
_CITED_MR = re.compile(r"\b(?:mr|merge request)\s+!?(\d+)\b|(?<![\w&])!(\d+)\b", re.IGNORECASE)


def _digests() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=AdminCardKind.DREAM_LESSON))


def listed(row: DeferredQuestion) -> list[GapSpec]:
    return [GapSpec(**lesson) for lesson in row.evidence.get(LESSONS_KEY, [])]


def _answer(row: DeferredQuestion) -> str:
    """The option an admin picked on a digest, or their own words on the card that asks for them; "" for neither."""
    if not row.answered_by_an_admin:
        return ""
    if not row.options_json:
        return row.answer_text.strip()
    option = match_action_option(row.options_json, row.answer_text)
    return option.label if option else ""


def _is_applied(row: DeferredQuestion) -> bool:
    return ADMIN_RULE_KEY in row.evidence or _answer(row).lower() == APPLY


def _asked_as(gap: GapSpec) -> tuple[str, str]:
    return gap.cluster_key or gap.gap_key, gap.title


def _asked_today(rows: list[DeferredQuestion]) -> bool:
    today = timezone.localdate()
    return any(timezone.localdate(row.created_at) == today and row.options_json for row in rows)


def cleared(gaps: list[GapSpec], umbrella_url: str) -> list[GapSpec]:
    """The gaps an admin applied; new ones go on one card a day, at most eight of them, and wait for it otherwise."""
    rows = _digests()
    applied = {gap.gap_key for row in rows if _is_applied(row) for gap in listed(row)}
    asked = [gap for row in rows for gap in listed(row)]
    known = {gap.gap_key for gap in asked} | {_asked_as(gap) for gap in asked}
    new = [gap for gap in gaps if gap.gap_key not in known and _asked_as(gap) not in known]
    if new and not _asked_today(rows):
        _raise(new[:MAX_LESSONS], umbrella_url)
    return [gap for gap in gaps if gap.gap_key in applied]


def _umbrella(umbrella_url: str) -> CardSubject:
    if _WEB_LINK.match(umbrella_url):
        return CardSubject.issue(umbrella_url, UMBRELLA_TITLE)
    return CardSubject.factory(UMBRELLA_TITLE)


def _options(recommended: str) -> tuple[CardOption, ...]:
    order = [recommended, *(label for label in (APPLY, SKIP, EDIT) if label != recommended)]
    return tuple(CardOption(label, _DOES[label], recommended=label == recommended) for label in order)


def _cited_ticket(number: str, pk: str) -> Ticket | None:
    if pk and (named := Ticket.objects.filter(pk=pk).first()):
        return named
    matches = {
        ticket.issue_url: ticket
        for ticket in Ticket.objects.filter(issue_url__endswith=f"/{number}")
        if derive_issue_number(ticket.issue_url) == number
    }
    return next(iter(matches.values())) if len(matches) == 1 else None


def _merge_request_link(pull: PullRequest) -> tuple[str, str]:
    return render_ref(f"merge request {pull.iid}", title=pull.state), pull.url


def _cited_merge_request(number: str) -> PullRequest | None:
    pulls = {pull.url: pull for pull in PullRequest.objects.filter(iid=number).exclude(url="")}
    return next(iter(pulls.values())) if len(pulls) == 1 else None


@dataclass(frozen=True, slots=True)
class _Lesson:
    """One lesson as its ledger row holds it, with the runs and merge requests its evidence names."""

    gap: GapSpec
    rule: str
    citation: str
    destination: str
    runs: tuple[str, ...]
    links: tuple[tuple[str, str], ...]

    @classmethod
    def read(cls, gap: GapSpec) -> "_Lesson":
        row = ConsolidatedMemory.objects.filter(cluster_key=gap.cluster_key).first()
        title = gap.title.partition(": ")[2] or gap.title
        rule = " ".join((row.rule if row and row.rule else f"{title} {gap.detail}").split())
        citation = " ".join(row.verified_citation.split()) if row else ""
        tickets = [_cited_ticket(issue or bare, pk) for issue, pk, bare in _CITED_ISSUE.findall(citation)]
        found = list(dict.fromkeys(ticket for ticket in tickets if ticket is not None))
        pulls = [pull for ticket in found for pull in ticket.pull_requests.exclude(url="")]
        pulls += [pull for mr, bare in _CITED_MR.findall(citation) if (pull := _cited_merge_request(mr or bare))]
        links = [
            *(
                (render_ref(f"issue {derive_issue_number(t.issue_url)}", title=_ticket_title(t)), t.issue_url)
                for t in found
            ),
            *map(_merge_request_link, pulls),
        ]
        return cls(
            gap=gap,
            rule=rule,
            citation=citation,
            destination=row.durable_destination.strip() if row else "",
            runs=tuple(ticket.issue_url for ticket in found),
            links=tuple(dict.fromkeys(links)),
        )

    def waiting(self, waiting_keys: set[str]) -> bool:
        return self.gap.gap_key in waiting_keys

    def related_to(self, other: "_Lesson") -> str:
        same = [
            *(["comes from the same run"] if set(self.runs) & set(other.runs) else []),
            *(["changes the same code"] if self.destination and self.destination == other.destination else []),
        ]
        return " and ".join(same)

    def shown(self, number: int, related: list[str]) -> str:
        kind = self.gap.title.partition(": ")[0]
        whole = self.rule if self.rule.endswith((".", "!", "?")) else f"{self.rule}."
        if first_sentence(self.rule).rstrip(".") != self.rule.rstrip("."):
            summary = shortened(plain_words(first_sentence(self.rule)), MAX_SENTENCE_CHARS, whole_at=self.rule)
            text = f"{number}. {kind}, in short: {summary} In full: {whole}"
        else:
            text = f"{number}. {kind}: {whole}"
        if self.citation:
            text += f" Found in: {self.citation}"
        if self.destination:
            text += f" Fix goes in: {self.destination}."
        return " ".join([text, *related])


def _ticket_title(ticket: Ticket) -> str:
    fallback = neutral_link_label(ticket.issue_url)
    return safe_ticket_card_title(ticket.card_description, ticket.extra, fallback, url=ticket.issue_url)


def _related(lesson: _Lesson) -> list[str]:
    """A line for each lesson on another open digest card that shares this lesson's run or code."""
    lines = []
    for row in _digests():
        if not row.is_pending:
            continue
        for other in map(_Lesson.read, listed(row)):
            if other.gap.gap_key != lesson.gap.gap_key and (how := lesson.related_to(other)):
                lines.append(f"Related: the lesson on question {row.pk} {how}; answer them together.")
                break
    return lines


def _advice(lessons: list[_Lesson], umbrella_url: str) -> tuple[str, str]:
    """The option to recommend and the one checked fact that says why."""
    host = umbrella_ticket(umbrella_url)
    waiting = {entry.get("gap_key", "") for entry in pending_entries(host)} if host is not None else set()
    if all(lesson.waiting(waiting) for lesson in lessons):
        return SKIP, "Every lesson here is already waiting for work on the dream umbrella, so applying adds nothing."
    if all(lesson.citation for lesson in lessons):
        return APPLY, "Each lesson cites what went wrong on a real run, and no work item holds it yet."
    return APPLY, "No work item holds these lessons yet."


def _card(lessons: list[GapSpec], question: str, umbrella_url: str, *, with_options: bool = True) -> QuestionCard:
    read = [_Lesson.read(gap) for gap in lessons]
    recommended, reason = _advice(read, umbrella_url)
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(f"The dream run found {counted(len(read), 'new lesson')}.", reason),
        blocker="Only you decide what the factory changes about itself.",
        why="Nothing is built from a lesson until you say so.",
        options=_options(recommended) if with_options else (),
        about=_umbrella(umbrella_url),
        links=tuple(dict.fromkeys(link for lesson in read for link in lesson.links)),
    )
    quote = " ".join(lesson.shown(n, _related(lesson)) for n, lesson in enumerate(read, start=1))
    if card.quote_problems(question, quote) and not (unlinked := replace(card, links=())).quote_problems(
        question, quote
    ):
        return unlinked.with_quote(question, quote)
    return card.with_quote(question, quote)


def _record(
    question: str, lessons: list[GapSpec], umbrella_url: str, card: QuestionCard, *, again_of: str = ""
) -> DeferredQuestion:
    digest = hashlib.sha256("\n".join(sorted(gap.gap_key for gap in lessons)).encode()).hexdigest()[:16]
    suffix = "" if card.options else ":words"
    marker = again_of or f"{AdminCardKind.DREAM_LESSON}{digest}{suffix}"
    row = DeferredQuestion.record(question, dedupe_marker=marker, card=card)
    if LESSONS_KEY not in row.evidence:
        row.evidence |= {LESSONS_KEY: [asdict(gap) for gap in lessons], UMBRELLA_KEY: umbrella_url}
        row.save(update_fields=["evidence"])
    return row


def _raise(lessons: list[GapSpec], umbrella_url: str) -> DeferredQuestion:
    question = "Shall I turn these new lessons from the dream run into work?"
    for count in range(len(lessons), 0, -1):
        if not (card := _card(lessons[:count], question, umbrella_url)).problems(question):
            return _record(question, lessons[:count], umbrella_url, card)
    return _record(question, lessons[:1], umbrella_url, _card(lessons[:1], question, umbrella_url))


def _keep_as_memory(lessons: list[GapSpec]) -> None:
    keys = [gap.cluster_key for gap in lessons]
    for row in ConsolidatedMemory.objects.needs_ticket().filter(cluster_key__in=keys):
        row.classify_user_specific()


def _queue(lessons: list[GapSpec], umbrella_url: str) -> None:
    from teatree.loops.backlog_sweep.loop import nudge_for_dream_gaps
    from teatree.loops.dream import batch_promote

    batch = batch_promote.PromotionBatch(pending=lessons)
    if batch_promote.promote_batch(umbrella_url=umbrella_url, batch=batch).queued:
        nudge_for_dream_gaps()


def _use_their_words(row: DeferredQuestion, words: str, umbrella_url: str) -> None:
    key = f"admin-rule-{hashlib.sha256(words.encode()).hexdigest()[:16]}"
    pointer = admin_rule_pointer(f"question {row.pk}")
    rule = ConsolidatedMemory.record_cluster(
        cluster_key=key,
        rule=pointer,
        source_files=[],
        member_count=1,
        max_member_weight=1,
        is_binding=False,
        durable_destination=MUST_FIX_DESTINATION,
        verified_citation=f"question {row.pk}",
    )
    rule.classify_core_gap()
    theirs = GapSpec(gap_key=key, title=gap_title("Admin rule", pointer), cluster_key=key)
    row.evidence |= {LESSONS_KEY: [asdict(theirs)], ADMIN_RULE_KEY: key}
    row.save(update_fields=["evidence"])
    _queue([theirs], umbrella_url)


def apply_answer(row: DeferredQuestion) -> bool:
    """Apply queues, skip keeps as memory, a wording card keeps its words and queues a pointer to it; else ask again."""
    answer, lessons, umbrella_url = _answer(row), listed(row), str(row.evidence.get(UMBRELLA_KEY, ""))
    if not row.answered_by_an_admin:
        return False
    if not answer:
        card = _card(lessons, row.question, umbrella_url)
        _record(row.question, lessons, umbrella_url, card, again_of=f"{row.dedupe_marker}:{row.pk}")
        return True
    match answer.lower():
        case "apply":
            _queue(lessons, umbrella_url)
        case "skip":
            _keep_as_memory(lessons)
        case "edit":
            wording = "Which wording shall I use as the rule in the place of these lessons?"
            _record(wording, lessons, umbrella_url, _card(lessons, wording, umbrella_url, with_options=False))
        case _:
            _keep_as_memory(lessons)
            _use_their_words(row, answer, umbrella_url)
    return True
