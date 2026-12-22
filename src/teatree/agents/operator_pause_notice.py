"""An operator pause is told as what it is: one run stopped by a named person, never a refused model account.

A pause parks its task far in the future so that only a resume releases it. That date is an implementation detail:
the notice names the run, its ticket and who paused it, and says it waits for a resume. It opens no access-failure
signal, so nothing chases it as a provider refusal.
"""

import logging

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.ticket_card_title import neutral_link_label, safe_ticket_card_title
from teatree.core.models import OPERATOR_PAUSED_PREFIX, Task
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions

logger = logging.getLogger(__name__)

#: Who a pause names when its text named nobody: the shell command was run without ``--by``.
UNNAMED_PAUSER = "an operator who gave no name"
KEY_PREFIX = "operator-pause"


def operator_pause_reason(by: str) -> str:
    """The park reason of an operator pause, naming who asked for it."""
    return f"{OPERATOR_PAUSED_PREFIX}paused by {by.strip() or UNNAMED_PAUSER}"


def is_operator_pause(reason: str) -> bool:
    return reason.startswith(OPERATOR_PAUSED_PREFIX)


def pauser_of(reason: str) -> str:
    """Who an operator-pause *reason* names."""
    named = reason.removeprefix(OPERATOR_PAUSED_PREFIX).removeprefix("paused by ").strip()
    return named or UNNAMED_PAUSER


def notice_text(task: Task, reason: str) -> str:
    """One line: who paused which run of which ticket, and that it waits for a resume."""
    ticket = task.ticket
    url = ticket.issue_url if ticket.issue_url.startswith(("https://", "http://")) else ""
    title = safe_ticket_card_title(ticket.card_description, ticket.extra, neutral_link_label(url), url=url)
    subject = f"<{url}|{title}>" if url else f'"{title}"'
    return (
        f"Paused by {pauser_of(reason)}: the {task.phase} run of {subject} stops here "
        "and starts again only when an admin resumes it."
    )


def announce_operator_pause(task: Task, reason: str, *, attempt_pk: int) -> None:
    """Tell the admins once per pause; a refused or failed notice is logged and never undoes the park."""
    try:
        notify_user_outcome(
            notice_text(task, reason),
            kind=NotifyKind.INFO,
            idempotency_key=f"{KEY_PREFIX}:{task.pk}:{attempt_pk}",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(factory_wide=True, linkify=False),
        )
    except Exception:
        logger.warning("Task %s: the notice of its operator pause was not sent", task.pk, exc_info=True)
