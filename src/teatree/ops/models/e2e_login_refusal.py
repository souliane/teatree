from typing import ClassVar

from django.db import IntegrityError, models, transaction
from django.utils import timezone


class E2eLoginRefusalManager(models.Manager["E2eLoginRefusal"]):
    def open_for(self, entry: str, customer: str) -> "E2eLoginRefusal | None":
        return self.filter(entry=entry, customer=customer, cleared_at__isnull=True).first()

    def refuses(self, entry: str, value_fingerprint: str) -> bool:
        return self.filter(entry=entry, value_fingerprint=value_fingerprint, cleared_at__isnull=True).exists()

    def stopping(self, ticket_pk: int) -> list["E2eLoginRefusal"]:
        return [row for row in self.all() if ticket_pk in row.tickets]

    def refuse(
        self, *, entry: str, customer: str, account: str, value_fingerprint: str, ticket_pk: int
    ) -> tuple["E2eLoginRefusal", bool]:
        """The open refusal of this login, created on its first refusal; the ticket is added to the ones it stops."""
        created = False
        if not self.filter(entry=entry, customer=customer, cleared_at__isnull=True).exists():
            try:
                with transaction.atomic():
                    self.create(
                        entry=entry, customer=customer, account=account, value_fingerprint=value_fingerprint, tickets=[]
                    )
                created = True
            except IntegrityError:
                created = False
        with transaction.atomic():
            row = self.select_for_update().get(entry=entry, customer=customer, cleared_at__isnull=True)
            if ticket_pk not in row.tickets:
                row.tickets = [*row.tickets, ticket_pk]
                row.save(update_fields=["tickets"])
        return row, created


class E2eLoginRefusal(models.Model):
    """A login a deployed test environment refused; no e2e signs in with it until its value changes or it is cleared."""

    entry = models.CharField(max_length=255)
    customer = models.CharField(max_length=64)
    account = models.CharField(max_length=255)
    value_fingerprint = models.CharField(max_length=16)
    refused_at = models.DateTimeField(default=timezone.now)
    cleared_at = models.DateTimeField(null=True, blank=True)
    cleared_why = models.CharField(max_length=255, blank=True, default="")
    tickets = models.JSONField(default=list)

    objects = E2eLoginRefusalManager()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["entry", "customer"],
                condition=models.Q(cleared_at__isnull=True),
                name="e2e_login_refusal_one_open_per_login",
            )
        ]

    def __str__(self) -> str:
        return f"{self.customer} {self.account} ({self.entry}) refused at {self.refused_at:%Y-%m-%d %H:%M} UTC"

    def clear(self, why: str) -> None:
        self.cleared_at, self.cleared_why = timezone.now(), why
        self.save(update_fields=["cleared_at", "cleared_why"])
