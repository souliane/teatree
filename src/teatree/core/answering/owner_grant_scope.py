"""What the owner's yes to a card records as a grant: never more than the card showed them."""

from dataclasses import dataclass

from teatree.core.modelkit.card_option import Recommendation, permission_line
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.merge_order import MergeOrder
from teatree.core.modelkit.owner_action import read_action
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_grant import ALL_GATES, GrantScope, canonical_subject
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.question_subject import subject_ticket
from teatree.core.models.thread_binding import ThreadBinding
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_dm_thread import TicketDmThread
from teatree.core.owner_grant_subjects import names_a_forge_item, ticket_subjects
from teatree.url_classify import pr_ref
from teatree.utils.url_slug import issue_url_forms


def answers_yes(question: DeferredQuestion, label: str) -> bool:
    recommended = Recommendation.of(question.options_json).choice
    return recommended is not None and recommended.label == label


def _item(url: str) -> str:
    return canonical_subject(issue_url_forms(url)[0])


def _shows(question: DeferredQuestion, line: str) -> bool:
    recommended = Recommendation.of(question.options_json).option
    return bool(line) and recommended is not None and recommended.description == line


def card_scope(question: DeferredQuestion) -> GrantScope | None:
    """The grant a yes to *question* records, or ``None`` for none.

    A one-time action card records none: its own action path carries it out once. A permission is recorded only
    when the yes option showed it with the link, and any other card never reaches outside its own ticket.
    """
    if read_action(question.evidence) is not None:
        return None
    evidence = question.evidence if isinstance(question.evidence, dict) else {}
    about = CardSubject.from_evidence(evidence.get("about"))
    url = about.url if about is not None and names_a_forge_item(about.url) else ""
    if gate := str(evidence.get("allows_gate", "")):
        shown = _shows(question, permission_line(gate, about))
        return GrantScope(gates=(gate,), subject=url) if url and shown else None
    ticket = subject_ticket(question)
    own = ticket_subjects(ticket) if ticket else []
    if url and own and _item(url) not in {_item(subject) for subject in own}:
        return None
    return GrantScope(subject=next(iter(own or ([url] if url else [])), f"question:{question.pk}"))


def named_gates(scope: GrantScope) -> tuple[str, ...]:
    """The gates *scope* names itself; a wildcard names none, so no one writer is read back for it."""
    return tuple(gate for gate in scope.gates if gate != ALL_GATES)


def _bound_ticket(overlay: str, channel: str, thread_ts: str) -> Ticket | None:
    binding = ThreadBinding.objects.filter(overlay=overlay, channel=channel, thread_ts=thread_ts).first()
    dm_thread = TicketDmThread.objects.filter(channel=channel, root_ts=thread_ts).first()
    return binding.ticket if binding else dm_thread.ticket if dm_thread else None


@dataclass(frozen=True, slots=True)
class UnresolvedRef:
    """A link or number of an order that names no one merge request: what it is and the merge requests it could be."""

    ref: str
    candidates: tuple[str, ...] = ()

    def sentence(self) -> str:
        return f"No order recorded for {self.ref}: it matches {_listed(self.candidates)}."


def _listed(links: tuple[str, ...]) -> str:
    if not links:
        return "no open merge request here"
    return links[0] if len(links) == 1 else f"{', '.join(links[:-1])} and {links[-1]}"


@dataclass(frozen=True, slots=True)
class OrderSubjects:
    """The merge requests an order covers, and the parts of it that name none or several."""

    urls: tuple[str, ...] = ()
    unresolved: tuple[UnresolvedRef, ...] = ()

    def question(self) -> str:
        sentences = " ".join(ref.sentence() for ref in self.unresolved)
        return f"{sentences} Reply with the link of the merge request you mean." if sentences else ""


def _live_merge_requests(ticket: Ticket | None) -> list[tuple[str, str]]:
    rows = PullRequest.objects.filter(ticket=ticket).live().values_list("url", "iid") if ticket else []
    return [(url, str(iid)) for url, iid in rows if names_a_forge_item(url)]


def _expanded(link: str) -> OrderSubjects:
    """A merge request link stands for itself; a ticket link for the merge requests the ticket has open now."""
    if pr_ref(link) is not None:
        return OrderSubjects((link,))
    tickets = Ticket.objects.filter(issue_url__in=issue_url_forms(link))
    live = [url for ticket in tickets for url, _iid in _live_merge_requests(ticket)]
    return OrderSubjects(tuple(live)) if live else OrderSubjects(unresolved=(UnresolvedRef(link),))


def _numbered(number: int, live: list[tuple[str, str]]) -> OrderSubjects:
    matches = tuple(url for url, iid in live if iid == str(number))
    return (
        OrderSubjects(matches)
        if len(matches) == 1
        else OrderSubjects(unresolved=(UnresolvedRef(f"!{number}", matches),))
    )


def merge_order_subjects(overlay: str, channel: str, thread_ts: str, order: MergeOrder) -> OrderSubjects:
    """What an approve or merge order covers, settled as it is written: a ticket link gives the ones open then.

    A number must match exactly one merge request open for its thread's ticket. A bare order covers what its
    card is about, else what its thread's ticket has open; a merge request opened later is never covered.
    """
    card = DeferredQuestion.objects.filter(slack_channel=channel, slack_ts=thread_ts).first() if thread_ts else None
    ticket = subject_ticket(card) if card else _bound_ticket(overlay, channel, thread_ts) if thread_ts else None
    live = _live_merge_requests(ticket)
    if order.urls or order.iids:
        parts = [*(_expanded(link) for link in order.urls), *(_numbered(number, live) for number in order.iids)]
        return OrderSubjects(
            tuple(dict.fromkeys(url for part in parts for url in part.urls)),
            tuple(ref for part in parts for ref in part.unresolved),
        )
    evidence = card.evidence if card and isinstance(card.evidence, dict) else {}
    about = CardSubject.from_evidence(evidence.get("about"))
    if about is not None and about.kind == SubjectKind.MERGE_REQUEST:
        return OrderSubjects((about.url,) if names_a_forge_item(about.url) else ())
    return OrderSubjects(tuple(url for url, _iid in live))


def thread_scope(overlay: str, channel: str, thread_ts: str) -> GrantScope | None:
    """The scope an owner order written in a Slack thread records, or ``None`` for none.

    A card's named permission is given only by the card's own yes, never by a message in its thread.
    """
    if not thread_ts:
        return None
    if card := DeferredQuestion.objects.filter(slack_channel=channel, slack_ts=thread_ts).first():
        scope = card_scope(card)
        return None if scope is None or named_gates(scope) else scope
    ticket = _bound_ticket(overlay, channel, thread_ts)
    subject = next(iter(ticket_subjects(ticket)), "") if ticket else ""
    return GrantScope(subject=subject) if subject else None
