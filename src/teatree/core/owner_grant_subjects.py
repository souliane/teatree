"""The subject strings an action belongs to: its ticket's issue URL and every pull request URL of that ticket."""

from collections.abc import Iterable
from pathlib import Path

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_subject import subject_ticket
from teatree.core.models.ticket import Ticket
from teatree.core.models.worktree import Worktree

_CONVERSATION_ANCHOR = "#slack="


def names_a_forge_item(url: str) -> bool:
    return url.startswith(("http://", "https://")) and _CONVERSATION_ANCHOR not in url


def ticket_subjects(ticket: Ticket) -> list[str]:
    urls = [ticket.issue_url, *ticket.pull_requests.values_list("url", flat=True)]  # ty: ignore[unresolved-attribute]
    return [url for url in urls if url and _CONVERSATION_ANCHOR not in url]


def ref_subjects(refs: Iterable[str]) -> list[str]:
    """The forge URLs among *refs* and every subject of the tickets whose pull requests they are."""
    urls = [ref for ref in refs if ref.startswith(("http://", "https://"))]
    tickets = Ticket.objects.filter(pull_requests__url__in=urls).distinct()
    return [*urls, *(subject for ticket in tickets for subject in ticket_subjects(ticket))]


def path_subjects(raw: str) -> list[str]:
    if not raw:
        return []
    target = Path(raw).resolve()
    for worktree in Worktree.objects.exclude(extra__worktree_path__isnull=True).select_related("ticket"):
        root = Path(worktree.worktree_path or "/").resolve()
        if target == root or root in target.parents:
            return ticket_subjects(worktree.ticket)
    return []


def question_subjects(question: DeferredQuestion) -> list[str]:
    """The card itself, its ticket's subjects, and the merge request or issue the card is about with its tickets."""
    from teatree.core.modelkit.card_subject import CardSubject

    ticket = subject_ticket(question)
    about = CardSubject.from_evidence(question.evidence.get("about")) if isinstance(question.evidence, dict) else None
    subjects = [*(ticket_subjects(ticket) if ticket else []), *(ref_subjects([about.url]) if about else [])]
    return [f"question:{question.pk}", *dict.fromkeys(subjects)]
