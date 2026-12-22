"""One standing health row per finished ticket whose newest teardown was refused: its reason and its next retry."""

from django_tasks_db.models import DBTaskResult

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.modelkit.ticket_card_title import shown_ticket_title
from teatree.core.models import Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.ref_render import render_ref


def _refusal(row: DBTaskResult) -> str:
    result = row.return_value
    if not isinstance(result, dict) or result.get("ok") is not False:
        return ""
    return str(result.get("detail") or "no reason recorded")


def refused_teardown_signals() -> SignalCollection:
    from teatree.core.tasks import TeardownDispatch

    holding = {
        ticket.pk: ticket
        for ticket in Ticket.objects.filter(state__in=Ticket.finished_states(), worktrees__isnull=False).distinct()
    }
    newest: dict[int, DBTaskResult] = {}
    finished = DBTaskResult.objects.finished().filter(
        task_path=TeardownDispatch.TASK_PATH, args_kwargs__args__0__in=list(holding)
    )
    for row in finished.order_by("finished_at"):
        newest[int(row.args_kwargs["args"][0])] = row
    signals = []
    for ticket_id, row in sorted(newest.items()):
        if not (reason := _refusal(row)):
            continue
        ticket = holding[ticket_id]
        retry = row.finished_at + TeardownDispatch.RETRY_COOLDOWN
        title = shown_ticket_title(ticket.card_description, ticket.extra, url=ticket.issue_url)
        signals.append(
            HealthSignal(
                fingerprint=f"refused-teardown:{ticket_id}",
                severity=KnownIssue.Severity.WARNING,
                kind="refused_teardown",
                overlay=ticket.overlay,
                summary=(
                    f"teardown of ticket {render_ref(f'#{ticket_id}', title=title)} was refused: "
                    f"{reason}; next try after {retry:%Y-%m-%d %H:%M} UTC"
                ),
                evidence_url=ticket.issue_url,
            )
        )
    return SignalCollection(tuple(signals))
