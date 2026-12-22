"""The owner's recorded words: a grant whose quote is found in its source passes the gates its scope names."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, cast

from django.db import models
from django.utils import timezone

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.hooks.gate_escape import covered_names, grantable

ALL_GATES = "*"
NO_REMOTE_WORK = "deleting work that exists on no remote"
SCANNING_OFF_WORK = "switching off secret scanning"
#: What an admin's recorded order never covers, in the words every brief that carries an order uses.
ORDER_NEVER_COVERS = (
    "a failing test or CI job, a review finding that is a real defect, a credential or a secret, "
    "personal data put into a repository, ticket, merge request, report, log or message, "
    "a force push or history rewrite of a default branch, switching off a safety gate, "
    f"{NO_REMOTE_WORK}, or a write to or a deletion on a production system"
)
#: Rule 1's corollary in skills/rules/RULES.md, word for word.
UNSHIPPED_WORK_RULE = (
    "written code ends merged, or discarded on purpose; push only to open a merge request and merge it as soon as "
    "possible, never to back work up"
)
_QUOTE_LOG_LIMIT = 400


class OwnerGrantError(ValueError):
    pass


def canonical_subject(text: str) -> str:
    return text.strip().rstrip("/").casefold()


@dataclass(frozen=True, slots=True)
class GrantScope:
    gates: tuple[str, ...] = (ALL_GATES,)
    subject: str = ""


@dataclass(frozen=True, slots=True)
class GrantWitness:
    """When the owner said it, and whether the quote is already known to be in the factory's record of its source."""

    said_at: datetime | None = None
    quote_found: bool | None = None


class OwnerGrantManager(models.Manager["OwnerGrant"]):
    def record(
        self,
        *,
        quote: str,
        source: str,
        recorded_by: str,
        scope: GrantScope | None = None,
        witness: GrantWitness | None = None,
    ) -> "OwnerGrant":
        gates, subject = (scope or GrantScope()).gates, (scope or GrantScope()).subject
        said_at, quote_found = (witness or GrantWitness()).said_at, (witness or GrantWitness()).quote_found
        if not quote.strip():
            message = "a grant needs the owner's words word for word, and the quote is empty"
            raise OwnerGrantError(message)
        if not source.strip():
            message = "a grant needs its source (Slack channel and message id, a session note or a ledger line)"
            raise OwnerGrantError(message)
        if not recorded_by.strip():
            message = "a grant needs the name of whoever recorded it"
            raise OwnerGrantError(message)
        names = [name.strip() for name in gates if name.strip()]
        if not names:
            message = f"a grant needs the gates it covers; use {ALL_GATES!r} for all of them"
            raise OwnerGrantError(message)
        found = (
            cast("bool", get_resolver("quote_in_record")(source.strip(), quote)) if quote_found is None else quote_found
        )
        return self.create(
            quote=quote,
            source=source.strip(),
            quote_found=found,
            gates=sorted(set(names)),
            subject=subject.strip(),
            recorded_by=recorded_by.strip(),
            said_at=said_at or timezone.now(),
        )

    def in_scope(self, subjects: Iterable[str]) -> list["OwnerGrant"]:
        """The verified grants that apply to an action on any of *subjects*, oldest first."""
        wanted = {canonical_subject(subject) for subject in subjects if subject.strip()}
        return [
            grant
            for grant in self.filter(quote_found=True).order_by("recorded_at", "pk")
            if not grant.subject or canonical_subject(grant.subject) in wanted
        ]

    def covering(self, gate: str, subjects: Iterable[str] = ()) -> "OwnerGrant | None":
        return next(iter(self._all_covering(gate, subjects, named=False)), None)

    def naming(self, gate: str, subject: str) -> "OwnerGrant | None":
        """The newest verified grant that lists *gate* itself and is scoped to exactly *subject*."""
        return next(iter(self.all_naming(gate, subject)), None)

    def all_naming(self, gate: str, subject: str) -> list["OwnerGrant"]:
        """Every verified grant that lists *gate* itself and is scoped to exactly *subject*, newest first."""
        return self._all_covering(gate, [subject], named=True) if canonical_subject(subject) else []

    def _all_covering(self, gate: str, subjects: Iterable[str], *, named: bool) -> list["OwnerGrant"]:
        wanted = [subject for subject in subjects if subject.strip()]
        verified = self.filter(quote_found=True).order_by("-recorded_at", "-pk")
        return [grant for grant in verified if grant.covers(gate, wanted, named=named)]


class OwnerGrant(models.Model):
    quote = models.TextField()
    source = models.CharField(max_length=512)
    quote_found = models.BooleanField(default=False)
    gates = models.JSONField(default=list)
    subject = models.CharField(max_length=1024, blank=True)
    recorded_by = models.CharField(max_length=255)
    said_at = models.DateTimeField(default=timezone.now)
    recorded_at = models.DateTimeField(default=timezone.now)

    objects: ClassVar[OwnerGrantManager] = OwnerGrantManager()

    class Meta:
        db_table = "teatree_owner_grant"
        ordering: ClassVar = ["-recorded_at", "-pk"]

    def __str__(self) -> str:
        return f"owner-grant<{self.pk}:{self.source}>"

    def covers(self, gate: str, subjects: Iterable[str], *, named: bool = False) -> bool:
        """The one definition of "this grant passes *gate* on one of *subjects*".

        A *named* check (the issue-note writer, the card relay, a standing order) acts toward a third party or hands a
        standing decision on, so only a grant that lists the gate itself and is bound to a subject passes it.
        """
        if not self.quote_found or not grantable(gate):
            return False
        if covered_names(gate).isdisjoint(self.gates) and (named or ALL_GATES not in self.gates):
            return False
        if not self.subject:
            return not named
        return canonical_subject(self.subject) in {canonical_subject(s) for s in subjects}

    def citation(self) -> str:
        quote = " ".join(self.quote.split())[:_QUOTE_LOG_LIMIT]
        mark = "" if self.quote_found else " [quote not found in its source]"
        return f'owner grant {self.pk}: "{quote}"{mark}'
