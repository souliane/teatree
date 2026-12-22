"""A test login a deployed test environment refused: one card per entry and value, never signed in with again.

An e2e run whose sign-in was refused, stated by its agent with ``ticket e2e-blocked --cause login`` or classified by
the harness, writes one ``E2eLoginRefusal`` row for the login it was handed; a debugging run, which is handed no
customer, writes it for the unknown one. The row stops every run of that login while the entry still holds the
refused value (compared by fingerprint).
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from teatree.agent_sandbox.dispatch_settlement import fail_dispatch
from teatree.agent_sandbox.e2e_login import E2E_LOGIN_ENTRY
from teatree.core.modelkit.task_failure_taxonomy import TEST_LOGIN_REFUSED_MARKER, FailureKind
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, ask_in_turn
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.forge_identity.types import Kind
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal, ForgeWrite
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store import secret_registry
from teatree.secret_store.pass_store import pass_or_default

NEW_VALUE_STORED = "a new value is stored under the entry"
UNKNOWN_CUSTOMER = "unknown"
UNKNOWN_ACCOUNT = "its test user"
REFUSED_LOGIN_KEY = "e2e_refused_login"
REFUSAL_WORDS = rf"{re.escape(FailureKind.TEST_LOGIN_REFUSED.value)}|test login refused"


@dataclass(frozen=True, slots=True)
class HandedLogin:
    """The test login a run signs in with for its customer, and the value it carries."""

    entry: str
    customer: str
    value: str

    @classmethod
    def of_run(cls, tenant_grant: str, login: str) -> "HandedLogin | None":
        handed = cls._of(tenant_grant, lambda _entry: login)
        return handed if handed.value else None

    @classmethod
    def of_store(cls, tenant_grant: str) -> "HandedLogin":
        return cls._of(tenant_grant, _stored_now)

    @classmethod
    def _of(cls, tenant_grant: str, value_of: Callable[[str], str]) -> "HandedLogin":
        tenant = (*tenant_grant.split(), "")[0] or UNKNOWN_CUSTOMER
        return cls(E2E_LOGIN_ENTRY, tenant, value_of(E2E_LOGIN_ENTRY))

    def standing_refusal(self) -> E2eLoginRefusal | None:
        """The open refusal of this login; one whose value has since changed is settled on the way."""
        row = E2eLoginRefusal.objects.open_for(self.entry, self.customer)
        if row is not None and row.value_fingerprint != fingerprint(self.value):
            row.clear(NEW_VALUE_STORED)
            return None
        return row

    def refuse(self, ticket_pk: int) -> E2eLoginRefusal:
        """Refuse this login for *ticket_pk*; its first refusal asks the admins for a new value of the entry."""
        if (row := self.standing_refusal()) is not None:
            E2eLoginRefusal.objects.refuse(
                entry=row.entry,
                customer=row.customer,
                account=row.account,
                value_fingerprint=row.value_fingerprint,
                ticket_pk=ticket_pk,
            )
            return row
        row, created = E2eLoginRefusal.objects.refuse(
            entry=self.entry,
            customer=self.customer,
            account=UNKNOWN_ACCOUNT,
            value_fingerprint=fingerprint(self.value),
            ticket_pk=ticket_pk,
        )
        if created:
            RefusedValue.of_row(row).ask()
        return row


def _stored_now(source: str) -> str:
    return pass_or_default(source)


def refusal_text(row: E2eLoginRefusal) -> str:
    return (
        f"{TEST_LOGIN_REFUSED_MARKER} test login refused: the {row.customer} test site refused the login "
        f"{row.account} (secret entry {row.entry}) on {row.refused_at:%Y-%m-%d at %H:%M} UTC, and no e2e signs in "
        f"with it until a new value is stored under {row.entry} or an admin clears the refusal"
    )


def refused_dispatch(task: Task, handed: HandedLogin | None) -> TaskAttempt | None:
    """End an e2e run before it starts when its login stands refused: its specs would sign in with it again."""
    if handed is None or handed.standing_refusal() is None:
        return None
    return fail_dispatch(task, refusal_text(handed.refuse(task.ticket_id)))


def record_refused_run(task: Task, attempt: TaskAttempt | None, handed: HandedLogin | None) -> None:
    """A refused sign-in, classified by the harness or stated by the run's agent, refuses the login for every run."""
    if (
        handed is not None
        and attempt is not None
        and not attempt.late_interruption
        and attempt.failure_kind == FailureKind.TEST_LOGIN_REFUSED
    ):
        handed.refuse(task.ticket_id)


def ticket_waits(ticket: Ticket, *, cooldown: timedelta) -> bool:
    """Whether a refused login still stops *ticket*: while the value its run was refused with is the one stored now."""
    rows = E2eLoginRefusal.objects.stopping(int(ticket.pk))
    for row in rows:
        if row.cleared_at is None and RefusedValue.of_row(row).replaced():
            row.clear(NEW_VALUE_STORED)
    if standing := [row for row in rows if row.cleared_at is None]:
        for row in standing:
            RefusedValue.of_row(row).ask(cooldown)
        return True
    refused_run = (
        TaskAttempt.objects.effective()
        .filter(task__ticket=ticket)
        .filter(Q(failure_kind=FailureKind.TEST_LOGIN_REFUSED) | Q(error__iregex=REFUSAL_WORDS))
        .order_by("-pk")
        .first()
    )
    refused = RefusedValue.kept_on(ticket, refused_run) or RefusedValue.unrecorded(ticket, refused_run)
    if any(row.cleared_at is not None and row.cleared_at >= refused.refused_at for row in rows) or refused.replaced():
        return False
    refused.ask(cooldown)
    return True


def _attempt_key(refused_run: TaskAttempt | None) -> str:
    return str(refused_run.pk) if refused_run is not None else "none"


@dataclass(frozen=True, slots=True)
class RefusedValue:
    """The value a test site refused for one login, as its card names it."""

    entry: str
    customer: str
    account: str
    value_fingerprint: str
    refused_at: datetime

    @classmethod
    def of_row(cls, row: E2eLoginRefusal) -> "RefusedValue":
        return cls(row.entry, row.customer, row.account, row.value_fingerprint, row.refused_at)

    @classmethod
    def kept_on(cls, ticket: Ticket, refused_run: TaskAttempt | None) -> "RefusedValue | None":
        """The refusal kept on *ticket* for *refused_run*; with no run, for one no attempt's text names."""
        kept = (ticket.extra or {}).get(REFUSED_LOGIN_KEY)
        if not isinstance(kept, dict) or kept.get("attempt") != _attempt_key(refused_run):
            return None
        return cls(
            kept["entry"], kept["customer"], kept["account"], kept["fingerprint"], datetime.fromisoformat(kept["at"])
        )

    @classmethod
    def unrecorded(cls, ticket: Ticket, refused_run: TaskAttempt | None) -> "RefusedValue":
        """A refusal no run recorded: the value last handed out before it, else the one stored when first seen."""
        refused_at = (refused_run.ended_at or refused_run.started_at) if refused_run is not None else timezone.now()
        granted = (
            ForgeWrite.objects.filter(
                method="GRANT",
                identity_kind=Kind.TEST_LOGIN.value,
                account=E2E_LOGIN_ENTRY,
                created_at__lte=refused_at,
            )
            .order_by("-created_at")
            .values_list("fingerprint", flat=True)
            .first()
        )
        value = granted or fingerprint(pass_or_default(E2E_LOGIN_ENTRY))
        refused = cls(E2E_LOGIN_ENTRY, UNKNOWN_CUSTOMER, UNKNOWN_ACCOUNT, value, refused_at)
        refused.keep_on(int(ticket.pk), refused_run)
        return refused

    def replaced(self) -> bool:
        """Whether a value other than the refused one is stored now; an unreadable or empty store replaces nothing."""
        return bool(current := _stored_now(self.entry)) and fingerprint(current) != self.value_fingerprint

    def keep_on(self, ticket_pk: int, refused_run: TaskAttempt | None) -> None:
        kept = {
            "attempt": _attempt_key(refused_run),
            "entry": self.entry,
            "customer": self.customer,
            "account": self.account,
            "fingerprint": self.value_fingerprint,
            "at": self.refused_at.isoformat(),
        }
        ticket = Ticket.objects.get(pk=ticket_pk)
        if (ticket.extra or {}).get(REFUSED_LOGIN_KEY) != kept:
            ticket.merge_extra(set_keys={REFUSED_LOGIN_KEY: kept})

    def ask(self, cooldown: timedelta | None = None) -> None:
        """One card per entry and refused value, asked again once after an answer or a dismissal left it stored."""
        ask_in_turn(self._step, cooldown=cooldown)

    def _step(self, occurrence: str, settled: DeferredQuestion | None) -> BlockedStep:
        del settled
        container = secret_registry.cluster_id(self.entry)
        where = (
            f"Update the key {self.entry} of the Secret Manager secret {container}."
            if container
            else f"Register {self.entry} with its Secret Manager secret in teatree.secret_store.secret_registry."
        )
        return BlockedStep(
            cause=BlockedCause.MISSING_CAPABILITY,
            subject=f"the e2e test login stored under {self.entry}",
            ask=(
                f"Login refused on {self.customer}, the password may have changed: can the new password of "
                f"{self.account} be stored where it is read?"
            ),
            stuck=(
                f"The {self.customer} test site refused {self.account} on {self.refused_at:%Y-%m-%d %H:%M} "
                f"UTC; no e2e signs in with it until the value stored under {self.entry} changes."
            ),
            checked=(
                where,
                (
                    "The factory keeps no copy: it reads that value on each check and runs the e2e again by itself "
                    "once it changes."
                ),
                "The factory does not try the refused value again, so the account is not locked further.",
                "Do not paste the password in Slack: a reply here is read and kept as text.",
            ),
            overlay=FACTORY_OVERLAY,
            facts=f"{self.entry}:{self.value_fingerprint}",
            occurrence=occurrence,
        )
