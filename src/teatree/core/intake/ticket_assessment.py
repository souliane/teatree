"""The one check before asking: before a card asks to start, resume or carry on a ticket's work, an agent run checks it.

Every producer of such a card calls :func:`assessment_before_asking` and raises its card only once that returns an
:class:`Assessment` for the ticket's current facts. ``None`` means a check is running, this ticket's or another's (one
runs at a time), so the card waits for a later pass. The check is a read-only ``ticket_assessing`` task on the tier
the model settings give that phase; its returned ``ticket_assessment`` is stored by :func:`record_returned` under the
key of the facts it was given, so unchanged facts are never checked twice. A run that cannot start, ends without an
answer or outlives :data:`ASSESSMENT_DEADLINE` is stored as a failed check: the card is still raised, says what could
not be checked, and an admin decides.
"""

import datetime as dt
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from operator import itemgetter
from typing import TYPE_CHECKING, cast

from django.utils import timezone

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.intake.ticket_assessment_facts import (
    PEERS_KEY,
    AssessmentFacts,
    BranchFact,
    MergeRequestFact,
    OtherTicketFact,
    facts_key,
    held_facts,
    in_flight_ticket_facts,
    merged_requests,
    read_facts,
    related_work_merged,
)
from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import MAX_SENTENCE_CHARS, QuestionCard, checked_fact_problems
from teatree.core.models import Task, Ticket
from teatree.core.models.ticket_wanted_record import (
    ALREADY_DONE,
    CLOSED_ISSUE_VERDICTS,
    COMPLETION_PROOF_VERSION,
    NOT_NEEDED,
    PROCEEDS,
    UNKNOWN,
    VERDICTS,
    WAITS,
    WORK,
    WantedVerdict,
    record_verdict,
    stored_verdict,
)

if TYPE_CHECKING:
    from teatree.core.models.types import JSONObject

logger = logging.getLogger(__name__)
ASSESSMENT_DEADLINE = dt.timedelta(hours=1)
REQUEST_KEY = "assessment_request"
COMPLETION_INSTRUCTIONS = (
    "Return ALREADY_DONE only for a merged request with a closing reference to this issue, or verified delivery "
    "on the default branch of every recorded work repository. Name that proof. A mention-only merge is related "
    "work. Report the outstanding criteria in missing."
)
AGENT_ID = "ticket-assessor"
_WORDS_PER_ANSWER = 24
_MAX_LINKS = 6
#: Each answer's line when even its plain form breaks a card's rules: the card is still raised.
_SAFE_LINES = (
    "Still needed: the words found cannot be shown on a card.",
    "Already done: the words found cannot be shown on a card.",
    "Missing: the words found cannot be shown on a card.",
    "Waiting on others: the words found cannot be shown on a card.",
)
_SAFE_PAIRS = (
    "Still needed and already done: the words found cannot be shown on a card.",
    "Missing and waiting on others: the words found cannot be shown on a card.",
)
_SHOWN_STATES = {"opened": "open", "merged": "merged", "closed": "closed", "open": "open"}


class Recommendation(StrEnum):
    START = "start it"
    WAIT = "wait"
    CLOSE_AS_DONE = "close it as done or no longer needed"
    NEEDS_ANSWER = "get an answer first"


RECOMMENDED: Mapping[str, Recommendation] = {
    WORK: Recommendation.START,
    UNKNOWN: Recommendation.NEEDS_ANSWER,
    **dict.fromkeys(WAITS, Recommendation.WAIT),
    **dict.fromkeys(NOT_NEEDED, Recommendation.CLOSE_AS_DONE),
}


def completion_proof(facts: AssessmentFacts) -> tuple[str, ...]:
    """The closing requests or verified default-branch commits that establish delivery of this ticket."""
    closing = tuple(row["url"] for row in merged_requests(facts) if row["url"])
    return closing or tuple(
        f"{repo} default branch at {head}" for repo, head in facts.get("verified_default_branches", {}).items()
    )


def claim_confirmed(verdict: str, target: str, facts: AssessmentFacts, peers: list[OtherTicketFact]) -> bool:
    """Whether the forge's structured facts bear out a verdict that would hold work back, whatever text it read.

    Done needs a closing request or verified work on the default branch. The other claims need a closed
    issue or an in-flight ticket sharing a repository. A verdict that holds nothing back needs no confirmation.
    """
    if verdict in PROCEEDS:
        return True
    if verdict == ALREADY_DONE:
        return bool(completion_proof(facts))
    if verdict in CLOSED_ISSUE_VERDICTS:
        return facts["issue"]["state"].casefold() == "closed"
    repos = set(facts["ticket"]["repos"])
    return any(str(peer["id"]) == target and not repos.isdisjoint(peer["repos"]) for peer in peers)


def record_checked_verdict(
    ticket: Ticket, verdict: WantedVerdict, facts: AssessmentFacts | None, peers: list[OtherTicketFact]
) -> WantedVerdict:
    confirmed = (
        facts is not None and not verdict.failed and claim_confirmed(verdict.verdict, verdict.target, facts, peers)
    )
    if verdict.verdict == ALREADY_DONE:
        if confirmed and facts is not None:
            verdict = replace(
                verdict,
                evidence=tuple(dict.fromkeys((*completion_proof(facts), *verdict.evidence))),
                proof_repositories=tuple(sorted(set(facts["ticket"]["repos"]))),
                default_branch_proof=not merged_requests(facts),
            )
        else:
            verdict = replace(
                verdict,
                verdict=UNKNOWN,
                target="",
                reason="Completion could not be verified.",
                still_needed="unknown",
                done=(),
                missing=("proof that the outstanding work was delivered",),
                evidence=(),
            )
    return record_verdict(ticket, replace(verdict, confirmed=confirmed))


def _day(stamp: str) -> str:
    """*stamp* as a day in words, as a card reads it."""
    try:
        when = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return stamp[:10] or "a date not recorded"
    return f"{when.day} {when:%B %Y}"


def _fitted(lines: tuple[str, ...], room: int) -> tuple[str, ...]:
    """*lines* as they are when there is room, else joined in pairs into one sentence each."""
    if room >= len(lines):
        return lines
    pairs = zip(lines[::2], lines[1::2], strict=True)
    joined = (f"{first.rstrip('.')}; {second[:1].lower()}{second[1:]}" for first, second in pairs)
    return tuple(
        line if len(line) <= MAX_SENTENCE_CHARS else line[: MAX_SENTENCE_CHARS - 2] + "\u2026." for line in joined
    )


def _branch_words(work: list[BranchFact]) -> str:
    titles = [title for row in work for title in row["titles"][:3]]
    commits = sum(row["ahead"] for row in work)
    return "; ".join(titles) if titles else (f"{commits} commit(s) on the branch" if commits else "")


def _clipped(text: str) -> str:
    words = text.split()
    return " ".join(words[:_WORDS_PER_ANSWER]) + (" …" if len(words) > _WORDS_PER_ANSWER else "")


def _line(label: str, text: str, *, clip: bool = True) -> str:
    """One plain sentence a card accepts: ``label: text``, at most :data:`MAX_SENTENCE_CHARS` characters."""
    body = _clipped(text) if clip else text
    sentence = one_sentence(f"{label}: {body}" if body else label)
    return sentence if len(sentence) <= MAX_SENTENCE_CHARS else sentence[: MAX_SENTENCE_CHARS - 2] + "…."


@dataclass(frozen=True, slots=True)
class Assessment:
    """What the check found for one ticket, in the words and links a card shows.

    ``read_failed``: a forge read behind *facts* was tried and went unanswered, so they cannot show a change.
    """

    verdict: WantedVerdict
    facts: AssessmentFacts
    read_failed: bool = False

    @staticmethod
    def returned_word(returned: Mapping[str, object]) -> str:
        """The verdict word a ``ticket_assessing`` run returned, as its recorder and the decision model both read it."""
        return str(returned.get("verdict") or "").strip().upper()

    @property
    def held_by(self) -> tuple[str, ...]:
        """What holds the work for others, read from the issue itself, so it shows even when the run failed."""
        labels = (
            f'it is labelled "{label}"' for label in self.facts["issue"]["labels"] if "blocked" in label.casefold()
        )
        waits = (
            f'it waits on the open issue "{issue["title"]}"'
            for issue in self.facts["linked_issues"]
            if issue["link"] == "is_blocked_by" and issue["state"] != "closed"
        )
        return (*labels, *waits)

    @property
    def recommendation(self) -> Recommendation | None:
        """The option the card marks; ``None`` when the check failed and the issue names nothing holding it."""
        if self.verdict.failed:
            return Recommendation.WAIT if self.held_by else None
        found = RECOMMENDED.get(self.verdict.verdict, Recommendation.NEEDS_ANSWER)
        if found is Recommendation.CLOSE_AS_DONE and not self.verdict.confirmed:
            return Recommendation.NEEDS_ANSWER
        return Recommendation.WAIT if found is Recommendation.START and self.held_by else found

    def plain(self) -> "Assessment":
        """The same check with no words people or a model wrote, for a card whose words its checks refuse."""
        branches = [BranchFact(**{**row, "titles": []}) for row in self.facts.get("branches", [])]
        return replace(
            self,
            verdict=replace(self.verdict, still_needed="", done=(), missing=(), blockers=(), reason=""),
            facts=cast("AssessmentFacts", {**self.facts, "branches": branches}),
        )

    def _merged_mentions(self) -> str:
        closing, related = merged_requests(self.facts), related_work_merged(self.facts)
        parts = [f"{len(closing)} merged merge request(s) close it"] if closing else []
        if related:
            parts.append(f"related work merged in {len(related)} merge request(s) linked below, none closing it")
        return "; ".join(parts)

    def branch_work(self) -> list[BranchFact]:
        """The ticket's branches holding commits the default branch lacks, the oldest work first."""
        rows = [row for row in self.facts.get("branches", []) if row["ahead"]]
        return sorted(rows, key=itemgetter("since"))

    def lines(self, *, room: int = 4) -> tuple[str, ...]:
        """The four answers in *room* lines, four or two pairs; a line a card refuses is shown plain, never dropped."""
        shown, plain = _fitted(self.written_lines(), room), _fitted(self.plain().written_lines(), room)
        safe = _SAFE_LINES if len(shown) == len(_SAFE_LINES) else _SAFE_PAIRS
        return tuple(
            line if not checked_fact_problems(line) else fallback if not checked_fact_problems(fallback) else spare
            for line, fallback, spare in zip(shown, plain, safe, strict=True)
        )

    def written_lines(self) -> tuple[str, str, str, str]:
        """The four answers, one plain sentence each; the last also names what could not be checked."""
        verdict = self.verdict
        judged = ", ".join(part for part in (verdict.in_words, verdict.reason) if part)
        needed = verdict.still_needed or ("not known, the check did not finish" if verdict.failed else judged)
        work = self.branch_work()
        done = "; ".join(verdict.done) or self._merged_mentions() or _branch_words(work) or "nothing found"
        done_label = "Already done"
        if self.facts.get("verified_default_branches") and verdict.verdict == ALREADY_DONE and verdict.confirmed:
            done_label = "Already done on the default branch"
            done = "; ".join(verdict.done) or "the verified commit delivers the ticket"
        elif not merged_requests(self.facts) and work:
            done_label = f"Mostly done since {_day(work[0]['since'])}, on a branch not yet merged"
        elif verdict.done and not merged_requests(self.facts):
            done_label = "Done by the check's reading, which no merged merge request confirms"
        waiting = _clipped("; ".join((*self.held_by, *verdict.blockers)) or "nothing found")
        unchecked = f"; I could not check {_clipped('; '.join(verdict.unchecked))}" if verdict.unchecked else ""
        return (
            _line("Still needed", needed),
            _line(done_label, done),
            _line("Missing", "; ".join(verdict.missing) or "not known"),
            _line("Waiting on others", waiting + unchecked, clip=False),
        )

    def advice(self) -> str:
        """The advice in one sentence, or that the check did not finish and so gives none."""
        if self.verdict.failed:
            return "The check before asking did not finish, so I give no advice."
        reason = f": {_clipped(self.verdict.reason)}" if self.verdict.reason else ""
        return _line(f"My advice is to {self.recommendation or Recommendation.NEEDS_ANSWER}{reason}", "", clip=False)

    def short(self) -> str:
        """A few words for a card that lists several tickets."""
        return "check failed" if self.verdict.failed else f"advice: {self.recommendation}"

    def links(self) -> tuple[tuple[str, str], ...]:
        """The merge requests and issues that name the ticket's issue, each with its state and author in words."""
        requests = (
            (_words(row["state"], "merge request", by=row["author"]) + _closing_words(row), row["url"])
            for row in self.facts["related_merge_requests"]
        )
        issues = ((_words(row["state"], "linked issue"), row["url"]) for row in self.facts["linked_issues"])
        return tuple(link for link in (*requests, *issues) if link[1])[:_MAX_LINKS]


def _closing_words(row: MergeRequestFact) -> str:
    if row["state"].casefold() != "merged":
        return ""
    return ", closing it" if row.get("closes") else ", related work"


def _words(state: str, what: str, *, by: str = "") -> str:
    shown = f"{_SHOWN_STATES.get(state, state)} {what}".strip()
    return f"{shown} by {by}" if by else shown


def fitted_card(assessment: Assessment, build: Callable[[Assessment], QuestionCard], question: str) -> QuestionCard:
    """The card *build* makes from *assessment*, or from its plain form when the model's words would refuse it."""
    card = build(assessment)
    return build(assessment.plain()) if card.problems(question) else card


def stored_assessment(ticket: Ticket, verdict: WantedVerdict) -> Assessment:
    """*verdict* as a card shows it, with no forge read: safe under the ticket's lock, as the parking card is raised.

    The facts are the ones the check was given when they match the verdict's key, else only what the factory holds.
    """
    request = _request(ticket)
    given = request.get("facts")
    if request.get("key") == verdict.key and isinstance(given, dict):
        return Assessment(verdict, cast("AssessmentFacts", given))
    return Assessment(verdict, held_facts(ticket))


def _request(ticket: Ticket) -> Mapping[str, object]:
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    request = extra.get(REQUEST_KEY)
    return request if isinstance(request, dict) else {}


def assessment_request_for(task: Task) -> Mapping[str, object]:
    request = _request(task.ticket)
    return request if request.get("task") == task.pk else {}


def requested_peers(request: Mapping[str, object]) -> list[OtherTicketFact]:
    """A run queued before peers were captured had no other tickets to assess."""
    peers = request.get(PEERS_KEY)
    return cast("list[OtherTicketFact]", peers) if isinstance(peers, list) else []


def _another_check_running() -> bool:
    fresh = timezone.now() - ASSESSMENT_DEADLINE
    return Task.objects.filter(
        phase=TICKET_ASSESSING_PHASE, status__in=Task.Status.active(), created_at__gte=fresh
    ).exists()


def _ended_without_answer(request: Mapping[str, object]) -> str:
    """Why the check's run gave no answer, or ``""`` while it may still give one."""
    task = Task.objects.filter(pk=request.get("task")).first()
    if task is None:
        return "its run is gone"
    if task.status in Task.Status.terminal():
        return "its run ended without an answer"
    return (
        "its run did not finish within an hour"
        if task.created_at and task.created_at < timezone.now() - ASSESSMENT_DEADLINE
        else ""
    )


def _failed(ticket: Ticket, facts: AssessmentFacts, key: str, why: str, *, read_failed: bool) -> Assessment:
    verdict = WantedVerdict(
        verdict=UNKNOWN,
        reason=why,
        key=key,
        unchecked=(*facts["unchecked"], f"the ticket as a whole, because {why}"),
        failed=True,
    )
    record_verdict(ticket, verdict)
    return Assessment(verdict, facts, read_failed)


def _dispatch(ticket: Ticket, *, key: str, facts: AssessmentFacts) -> Task:
    request: JSONObject = {
        "key": key,
        "facts": facts,
        PEERS_KEY: in_flight_ticket_facts(ticket),
        "at": timezone.now().isoformat(),
    }
    ticket.merge_extra(set_keys={REQUEST_KEY: request})
    task = create_phase_task(
        ticket,
        phase=TICKET_ASSESSING_PHASE,
        agent_id=AGENT_ID,
        reason=f"Check ticket {ticket.pk} before a card asks an admin about its work",
    )
    ticket.merge_extra(merge_into_dicts={REQUEST_KEY: {"task": task.pk}})
    return task


def assessment_before_asking(ticket: Ticket) -> Assessment | None:
    """The check of *ticket* for its current facts; ``None`` while one runs, so the card waits a pass.

    Never call it under a lock: it reads the forge. The ticket's stored check is read afresh, since its run
    records it on another copy of the row.
    """
    ticket = Ticket.objects.get(pk=ticket.pk)
    read = read_facts(ticket)
    facts = read.facts
    key = facts_key(facts)
    if (stored := stored_verdict(ticket)) is not None and stored.key == key:
        return Assessment(stored, facts, read.failed)
    request = _request(ticket)
    if request.get("key") == key and "task" in request:
        why = _ended_without_answer(request)
        return _failed(ticket, facts, key, why, read_failed=read.failed) if why else None
    if _another_check_running():
        return None
    try:
        _dispatch(ticket, key=key, facts=facts)
    except Exception as refused:  # noqa: BLE001 — a check that cannot start still lets the card be raised
        logger.warning("The check of ticket %s could not start: %s", ticket.pk, type(refused).__name__)
        return _failed(ticket, facts, key, "it could not start", read_failed=read.failed)
    # A run that answered at once has stored its verdict already; otherwise the card waits a pass.
    answered = stored_verdict(Ticket.objects.get(pk=ticket.pk))
    return Assessment(answered, facts, read.failed) if answered is not None and answered.key == key else None


def _texts(returned: Mapping[str, object], name: str) -> tuple[str, ...]:
    items = returned.get(name)
    return tuple(str(item).strip() for item in items if str(item).strip()) if isinstance(items, list) else ()


def record_returned(task: Task, returned: Mapping[str, object]) -> bool:
    """Store what a ``ticket_assessing`` run returned for the facts it was given; ``False`` for no such run."""
    ticket = task.ticket
    if not (request := assessment_request_for(task)):
        return False
    facts = request.get("facts")
    given = facts.get("unchecked", []) if isinstance(facts, dict) else []
    word = Assessment.returned_word(returned)
    decided = word in VERDICTS
    target = str(returned.get("target") or "").strip().lstrip("#")
    checked = cast("AssessmentFacts", facts) if isinstance(facts, dict) else None
    evidence = _texts(returned, "evidence")
    if word == ALREADY_DONE and (
        checked is None or checked.get("completion_proof_version") != COMPLETION_PROOF_VERSION
    ):
        ticket.refresh_from_db()
        checked = read_facts(ticket).facts
        given = checked["unchecked"]
        evidence = ()
    record_checked_verdict(
        ticket,
        WantedVerdict(
            verdict=word if decided else UNKNOWN,
            target=target,
            reason=str(returned.get("reason") or "").strip() or ("" if decided else "the check returned no verdict"),
            evidence=evidence,
            key=str(request.get("key") or ""),
            still_needed=str(returned.get("still_needed") or "").strip(),
            done=_texts(returned, "done"),
            missing=_texts(returned, "missing"),
            blockers=_texts(returned, "blockers"),
            unchecked=(*(str(item) for item in given), *_texts(returned, "could_not_check")),
            failed=not decided,
        ),
        checked,
        requested_peers(request),
    )
    return True


__all__ = [
    "AGENT_ID",
    "ASSESSMENT_DEADLINE",
    "COMPLETION_INSTRUCTIONS",
    "RECOMMENDED",
    "REQUEST_KEY",
    "Assessment",
    "Recommendation",
    "assessment_before_asking",
    "assessment_request_for",
    "claim_confirmed",
    "completion_proof",
    "fitted_card",
    "record_checked_verdict",
    "record_returned",
    "requested_peers",
    "stored_assessment",
]
