import logging
import re
from dataclasses import dataclass

from django.db.models import Q

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.inbound_classifier import strip_urls
from teatree.utils.url_slug import is_synthetic_loop_umbrella_url, repo_namespaced_key

logger = logging.getLogger(__name__)
_URL_RE = re.compile(r"https?://[^\s|>]+")
TICKET_REF_RE = re.compile(r"(?<![\w/.\-])(?:(?P<repo>(?:[\w.\-]+/)*[\w.\-]+))?#(?P<number>\d+)\b")


@dataclass(frozen=True, slots=True)
class TicketRefs:
    overlay: str

    def named_in(self, text: str) -> list[Ticket]:
        found: dict[int, Ticket] = {}
        for lookup in self._lookups(text):
            matches = [t for t in Ticket.objects.for_overlay(self.overlay).filter(lookup) if self._expeditable(t)]
            if len(matches) == 1:
                found[matches[0].pk] = matches[0]
        return list(found.values())

    def in_thread(self, backend: MessagingBackend, *, channel: str, thread_ts: str) -> list[Ticket]:
        if not thread_ts:
            return []
        if (parked := self._parked_for(channel=channel, thread_ts=thread_ts)) is not None:
            return [parked]
        try:
            root = backend.fetch_message(channel=channel, ts=thread_ts)
        except Exception:
            logger.warning(
                "Expedite thread root unreadable for %s/%s, so no ticket context", channel, thread_ts, exc_info=True
            )
            return []
        named = self.named_in(str(root.get("text") or ""))
        return named if len(named) == 1 else []

    @staticmethod
    def _expeditable(ticket: Ticket) -> bool:
        return (
            bool(ticket.repo_namespaced_key)
            and not ticket.is_settled
            and not is_synthetic_loop_umbrella_url(ticket.issue_url)
        )

    def _parked_for(self, *, channel: str, thread_ts: str) -> Ticket | None:
        question = (
            DeferredQuestion.objects.filter(slack_channel=channel, slack_ts=thread_ts)
            .select_related("parked_task", "task_session")
            .order_by("-pk")
            .first()
        )
        if question is None:
            return None
        linked = question.parked_task or question.task_session
        if linked is None:
            return None
        ticket = Ticket.objects.for_overlay(self.overlay).filter(pk=linked.ticket_id).first()
        return ticket if ticket is not None and self._expeditable(ticket) else None

    @staticmethod
    def _lookups(text: str) -> list[Q]:
        lookups = [
            Q(repo_namespaced_key=key)
            for url in _URL_RE.findall(text)
            if (key := repo_namespaced_key(url.partition("#")[0]))
        ]
        for ref in TICKET_REF_RE.finditer(strip_urls(text)):
            if repo := ref["repo"]:
                qualified = f"{repo}#{ref['number']}"
                lookups.append(Q(repo_namespaced_key=qualified) | Q(repo_namespaced_key__endswith=f"/{qualified}"))
            else:
                lookups.append(Q(issue_number=ref["number"]))
        return lookups
