"""A refused access is told to the approver once and chased until it is fixed.

The failure is one open health signal naming what was refused, what it stops and how to fix it. The approver gets the
message with one explicit mention; the reminders follow the one cadence of ``reask_cadence`` for as long as the signal
stays open, and the signal closes when the access works again.
"""

import re
from datetime import UTC, datetime, timedelta

from django.utils import timezone

from teatree.core.factory.report import AccessFailure, AccessKind, ReportKind
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.reask_cadence import bump_due
from teatree.core.models import LIMIT_PARKED_PREFIX, OPERATOR_PAUSED_PREFIX
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_payload import mention_of
from teatree.core.notify_targets import resolve_user_id
from teatree.core.notify_types import NotifyOptions, NotifyOutcome, NotifyReason

_WORTH_TELLING = timedelta(minutes=1)
KEY_PREFIX = "access-failure"
_WAITS = "the work on that lane waits and starts again at"
_AT_FORMAT = "%Y-%m-%d %H:%M"
_RESTARTS_AT = re.compile(rf"{_WAITS} (?P<at>\d{{4}}-\d\d-\d\d \d\d:\d\d) UTC")

__all__ = [
    "AccessFailure",
    "AccessKind",
    "announce",
    "announce_park",
    "announce_refusal",
    "clear",
    "remind_open_failures",
]


def announce(failure: AccessFailure, *, now: datetime | None = None) -> NotifyOutcome:
    """Open *failure*'s signal and tell the approver, once per reminder gap while it stays open."""
    issue = failure.record()
    return _tell(issue, failure.text(), now or timezone.now())


def remind_open_failures(*, now: datetime | None = None) -> int:
    """Remind the approver of every access failure still open; the count of reminders newly sent."""
    moment = now or timezone.now()
    sent = 0
    for issue in KnownIssue.objects.open().filter(kind=ReportKind.ACCESS_REFUSED):
        if _settled(issue.summary, moment):
            KnownIssue.objects.resolve_fingerprint(issue.fingerprint)
            continue
        outcome = _tell(issue, issue.summary, moment)
        sent += int(outcome.sent and outcome.reason is not NotifyReason.ALREADY_SENT)
    return sent


def _settled(summary: str, moment: datetime) -> bool:
    """An operator pause was never a refused access, and a wait whose stated restart has passed is over."""
    if f"({OPERATOR_PAUSED_PREFIX}" in summary:
        return True
    restart = _RESTARTS_AT.search(summary)
    return restart is not None and datetime.strptime(restart["at"], _AT_FORMAT).replace(tzinfo=UTC) <= moment


def announce_park(reason: str, *, not_before: datetime, account: str = "") -> None:
    """Tell the approver a provider refused and work waits for its reset; a rotation waits for nothing."""
    moment = timezone.now()
    if reason.startswith(OPERATOR_PAUSED_PREFIX) or not_before - moment <= _WORTH_TELLING:
        return
    named = f"; the account is {account}" if account else ""
    announce(
        AccessFailure(
            kind=AccessKind.MODEL_PROVIDER,
            refused=f"The model provider refused a run ({reason.removeprefix(LIMIT_PARKED_PREFIX)})",
            effect=f"{_WAITS} {not_before.strftime(_AT_FORMAT)} UTC{named}",
            fix="nothing, unless the credential or the spend limit changes sooner",
            subject=f"{reason}:{not_before:%Y-%m-%d %H}",
            resumes_at=not_before,
        ),
        now=moment,
    )


def announce_refusal(reason: str) -> None:
    """Tell the approver a provider refused a run that no wait can mend: a person must fix the access."""
    announce(
        AccessFailure(
            kind=AccessKind.MODEL_PROVIDER,
            refused=f"The model provider refused a run ({reason})",
            effect="that run failed and the work it carried is not retried until the refusal is fixed",
            fix="renew or replace the credential, or raise the plan or spend limit, then requeue the task",
            subject=reason,
        )
    )


def clear(failure: AccessFailure) -> int:
    return failure.resolve()


_MODEL_REFUSAL = "The model provider refused a run ("
_MODEL_WORDS = (
    ("all_accounts_exhausted", "All model accounts have reached a usage limit"),
    ("provider_access_denied", "The model provider rejected the account's credential or permissions"),
    ("api_credit", "The model account has insufficient API credit"),
    ("provider_budget", "The model account reached its spending limit"),
    ("subscription_weekly", "The model account reached its weekly plan limit"),
    ("subscription_session", "The model account reached its current plan limit"),
    ("rate_limit", "The model provider temporarily limited requests"),
)


def _owner_text(text: str) -> str:
    if not text.startswith(_MODEL_REFUSAL):
        return text
    refused, separator, rest = text.partition(". Effect: ")
    effect, fix_separator, fix = rest.partition(". Fix: ")
    summary = next(
        (words for marker, words in _MODEL_WORDS if marker in refused), "The model provider refused this run"
    )
    if not separator or not fix_separator:
        return f"{summary}; its recorded error is on the factory's health report."
    effect = effect.replace(_WAITS, "work waits until")
    effect = effect.replace(
        "that run failed and the work it carried is not retried until the refusal is fixed",
        "the work stays stopped until access is restored",
    )
    fix = fix.removesuffix(".").replace("then requeue the task", "then retry the work")
    fix = fix.replace(
        "nothing, unless the credential or the spend limit changes sooner",
        "the account or spending limit may restore access sooner",
    )
    return f"{summary}. {effect[:1].upper()}{effect[1:]}. {fix[:1].upper()}{fix[1:]}."


def _tell(issue: KnownIssue, text: str, moment: datetime) -> NotifyOutcome:
    bump = bump_due(issue.first_seen, now=moment)
    return notify_user_outcome(
        f"{mention_of(resolve_user_id())} {_owner_text(text)}".strip(),
        kind=NotifyKind.INFO,
        idempotency_key=f"{KEY_PREFIX}:{AccessFailure.digest_from_fingerprint(issue.fingerprint)}:{bump}",
        audience=NotifyAudience.ADMIN_ESCALATION,
        options=NotifyOptions(factory_wide=True, linkify=False),
    )
