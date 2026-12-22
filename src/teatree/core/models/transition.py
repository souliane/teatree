from datetime import datetime
from itertools import starmap
from typing import TYPE_CHECKING, ClassVar

from django.apps import apps
from django.db import models

from teatree.core.modelkit.due_date import due_now_q
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket

if TYPE_CHECKING:
    from teatree.core.models.task import Task


class TicketTransitionQuerySet(models.QuerySet):
    def merge_entries(self) -> "TicketTransitionQuerySet":
        return self.filter(to_state=Ticket.State.MERGED).exclude(from_state__in=Ticket.merged_states())

    def recent_merges(self, limit: int) -> list[tuple[int, datetime]]:
        rows = (
            self.merge_entries()
            .filter(ticket__pull_requests__state=PullRequest.State.MERGED)
            .values("ticket_id")
            .annotate(merged_at=models.Min("created_at"))
            .order_by("-merged_at", "-ticket_id")[:limit]
        )
        return [(row["ticket_id"], row["merged_at"]) for row in rows]

    def state_edges(self) -> "TicketTransitionQuerySet":
        """The rows that record an actual move — the ticket's history.

        A reopened ticket (``reopen`` / ``reopen_for_followup`` / ``rework``) wants to
        know how it got where it is, so an edge is kept for as long as the ticket row
        exists. Real edges are a tiny share of the rows. They
        cost nothing; nothing prunes them.
        """
        return self.exclude(from_state=models.F("to_state"))

    def moved_back_over(self, task: "Task") -> bool:
        started = task.attempts.order_by("-started_at", "-pk").values("started_at")[:1]
        edges = self.state_edges().filter(ticket_id=task.ticket_id, created_at__gt=models.Subquery(started))
        return any(starmap(Ticket.state_retreats, edges.values_list("from_state", "to_state")))

    def merge_entry(self) -> "TicketTransition | None":
        """The newest edge that brought a ticket INTO merged from a pre-merged state."""
        return self.merge_entries().order_by("-created_at", "-pk").first()

    def excluding_each_tickets_boundary(self) -> "TicketTransitionQuerySet":
        """Drop each ticket's earliest and latest transition from the candidate set.

        The earliest is the ticket's creation proxy: ``Ticket`` carries no creation
        timestamp, so ``factory_signal_queries._fix_tickets_created_in`` dates a fix
        ticket by ``Min(created_at)`` over its transitions — pruning it moves that
        minimum FORWARD and can date an old ticket into the current S2 window. The
        latest is the ticket's last-activity signal, which the stale-ticket and
        stuck-redispatch scanners read as ``Max(created_at)``. Both cost one row.
        """
        by_recency = self.model.objects.filter(ticket_id=models.OuterRef("ticket_id"))
        return self.annotate(
            _earliest_pk=models.Subquery(by_recency.order_by("created_at", "pk").values("pk")[:1]),
            _latest_pk=models.Subquery(by_recency.order_by("-created_at", "-pk").values("pk")[:1]),
        ).exclude(models.Q(pk=models.F("_earliest_pk")) | models.Q(pk=models.F("_latest_pk")))

    def prunable(self) -> "TicketTransitionQuerySet":
        """Transitions safe to delete — decided per row, not per table.

        A ``from_state == to_state`` row records NO edge: the move it describes did not
        happen. Such a row is the only thing this lane touches, so a reopened ticket
        still has its complete history (:meth:`state_edges`) — the test that proves it
        is the deliverable here, not the deletion.

        The trigger is the ticket CLOSING, not a row aging: a closed ticket's
        operational residue is dead weight the moment it closes, and waiting out a
        window is arbitrary. Terminal is ``Ticket.finished_states()``, never a second
        hand-rolled list. An open ticket's rows are never touched.

        ``django.core.signals`` stopped writing these rows at the source, so
        this lane is the standing backstop for the residue and for any writer that
        guard does not cover — not the primary remedy.
        """
        return self.filter(
            ticket__state__in=Ticket.finished_states(), from_state=models.F("to_state")
        ).excluding_each_tickets_boundary()

    def lifecycle_diagram(self, ticket_id: int) -> str:
        """Build a Mermaid stateDiagram-v2 from the DISTINCT edges the ticket recorded.

        A state diagram is a set of edges, so a transition that ran many times still draws one
        arrow. Grouping in SQL keeps the query result and the diagram bounded by the FSM's own
        transition space, not by how long the ticket has been worked.
        """
        ticket = Ticket.objects.get(pk=ticket_id)
        edges = (
            self.filter(ticket_id=ticket_id)
            .values("from_state", "to_state", "triggered_by", "session_id")
            .annotate(first_seen=models.Min("created_at"))
            .order_by("first_seen")
        )

        lines = ["stateDiagram-v2", f"    [*] --> {ticket.State.NOT_STARTED}"]
        referenced: set[str] = {ticket.State.NOT_STARTED}

        for edge in edges:
            label = f"{edge['triggered_by']}()"
            if edge["session_id"]:
                label += f" S{edge['session_id']}"
            lines.append(f"    {edge['from_state']} --> {edge['to_state']}: {label}")
            referenced.update((edge["from_state"], edge["to_state"]))

        # mermaid v11 stateDiagram-v2 requires every state in a ``note`` to be defined
        # by an edge. Without recorded transitions a ticket whose state is not the
        # initial NOT_STARTED would dangle the note → render fails with
        # "No such shape: undefined".
        if ticket.state not in referenced:
            lines.append(f"    {ticket.State.NOT_STARTED} --> {ticket.state}")

        lines.append(f"    note right of {ticket.state}: current")

        return "\n".join(lines)


class TicketTransition(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="transitions")
    if TYPE_CHECKING:
        # Django synthesises this at class-prep time, so a static checker cannot see it.
        ticket_id: int

    session = models.ForeignKey(
        "core.Session",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transitions",
    )
    from_state = models.CharField(max_length=32)
    to_state = models.CharField(max_length=32)
    triggered_by = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TicketTransitionQuerySet.as_manager()

    class Meta:
        db_table = "teatree_tickettransition"
        ordering: ClassVar = ["created_at"]
        # Without these every window read (``standup``, ``checking``, the factory signals)
        # scans the whole table, and the prune's per-ticket boundary probe is quadratic.
        # ``(ticket, created_at)`` turns both into index seeks; the bare ``created_at`` index serves the
        # ticket-agnostic window readers.
        indexes: ClassVar = [
            models.Index(fields=["ticket", "created_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.from_state} → {self.to_state} ({self.triggered_by})"


class TicketPriorityChangeQuerySet(models.QuerySet):
    def admin_expedited_ticket_ids(self) -> frozenset[int]:
        """The tickets an active admin expedited through teatree, still due; a due date set on the forge only orders."""
        newest = self.model.objects.filter(ticket=models.OuterRef("ticket")).order_by("-pk").values("pk")[:1]
        rows = self.filter(models.Q(pk=models.Subquery(newest)), due_now_q("ticket__"), expedited=True)
        requests = list(rows.exclude(requested_by="").values_list("ticket_id", "requested_by"))
        identities = apps.get_model("core", "OperatorIdentity").objects
        authorised = {by: identities.may_authorize(by) for by in {by for _, by in requests}}
        return frozenset(ticket for ticket, by in requests if authorised[by])


class TicketPriorityChange(models.Model):
    """One expedite written or taken off a ticket's forge issue, and who asked for it."""

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="priority_changes")
    expedited = models.BooleanField()
    source = models.CharField(max_length=32)
    #: Who asked, as an operator identity key; an admin's expedite here is what makes the merge waiver issuable.
    requested_by = models.CharField(max_length=180, blank=True, default="")
    changed_at = models.DateTimeField(auto_now_add=True)

    objects = TicketPriorityChangeQuerySet.as_manager()

    class Meta:
        db_table = "teatree_ticketprioritychange"

    def __str__(self) -> str:
        return f"{'expedited' if self.expedited else 'expedite taken off'} ({self.source})"
