"""One row per use of an owner grant: which gate it passed, for whom, and whether its quote was found."""

from collections.abc import Iterable
from typing import ClassVar, NoReturn

from django.db import models
from django.utils import timezone

from teatree.core.models.owner_grant import OwnerGrant, OwnerGrantError


def _refuse_rewrite(*_args: object, **_kwargs: object) -> NoReturn:
    message = "grant uses are append-only"
    raise OwnerGrantError(message)


class OwnerGrantUseQuerySet(models.QuerySet["OwnerGrantUse"]):
    update = _refuse_rewrite
    delete = _refuse_rewrite


class OwnerGrantUseManager(models.Manager["OwnerGrantUse"].from_queryset(OwnerGrantUseQuerySet)):  # ty: ignore[unsupported-base]
    def pass_gate(self, gate: str, *, actor: str, subjects: Iterable[str] = ()) -> "OwnerGrantUse | None":
        wanted = [subject for subject in subjects if subject.strip()]
        grant = OwnerGrant.objects.covering(gate, wanted)
        if grant is None:
            return None
        return self.create(
            grant=grant,
            gate=gate,
            actor=actor,
            subject=wanted[0] if wanted else "",
            verified=grant.quote_found,
        )


class OwnerGrantUse(models.Model):
    grant = models.ForeignKey(OwnerGrant, on_delete=models.PROTECT, related_name="uses")
    gate = models.CharField(max_length=80)
    actor = models.CharField(max_length=255)
    subject = models.CharField(max_length=1024, blank=True)
    verified = models.BooleanField()
    used_at = models.DateTimeField(default=timezone.now)

    objects: ClassVar[OwnerGrantUseManager] = OwnerGrantUseManager()

    class Meta:
        db_table = "teatree_owner_grant_use"
        ordering: ClassVar = ["-used_at", "-pk"]

    delete = _refuse_rewrite

    def __str__(self) -> str:
        return f"owner-grant-use<{self.grant_id}:{self.gate}>"  # ty: ignore[unresolved-attribute]

    def save(self, *args: object, **kwargs: object) -> None:
        if not self._state.adding:
            _refuse_rewrite()
        super().save(*args, **kwargs)  # ty: ignore[invalid-argument-type]
