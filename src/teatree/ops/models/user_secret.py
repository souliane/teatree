"""One row per credential a person plugged into the factory: its container, fingerprint and state, never its value."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from teatree.core.models.operator_grant import OperatorGrant
from teatree.ops.models.operator import Operator
from teatree.secret_store.secret_value import SecretValueError, one_line_value
from teatree.secret_store.user_secret_ids import (
    CONSENT_KIND,
    LABELLED_KINDS,
    STORED_KINDS,
    normalized_handle,
    user_secret_id,
)

if TYPE_CHECKING:
    from teatree.secret_writer.client import PutResult

logger = logging.getLogger(__name__)
REMOVED_VALUE = "removed"
_FINGERPRINT_SALT = "teatree.user_secret.fingerprint"
_FINGERPRINT_LENGTH = 12
_LABELLED = sorted(LABELLED_KINDS)


class UserSecretError(ValueError):
    pass


def fingerprint(value: str) -> str:
    return salted_hmac(_FINGERPRINT_SALT, value, algorithm="sha256").hexdigest()[:_FINGERPRINT_LENGTH]


@sensitive_variables("value")
def store_value(operator: Operator, kind: str, label: str, value: str) -> "PutResult":
    """The one step that writes a person's token into the secret store."""
    from teatree.secret_writer.client import SecretWriterClient

    return SecretWriterClient().put(kind, operator.gitlab_handle, label or None, value)


@dataclass(frozen=True, slots=True)
class _Admission:
    operator: Operator
    kind: str
    label: str
    container_id: str
    fingerprint: str


class UserSecretManager(models.Manager["UserSecret"]):
    @sensitive_variables("value")
    def plug(self, operator: Operator, kind: str, label: str, value: str, *, by: str) -> "UserSecret":
        admission, value = self._admitted(operator, kind, label, value)
        return self._record(admission, store_value(operator, kind, label, value).version, by=by)

    @sensitive_variables("value")
    def _admitted(self, operator: Operator, kind: str, label: str, value: str) -> tuple["_Admission", str]:
        container_id = user_secret_id(kind, operator.gitlab_handle, label or None)
        if not operator.active:
            msg = f"{operator.gitlab_handle} is not an active operator"
            raise UserSecretError(msg)
        try:
            value = one_line_value(value)
        except SecretValueError as exc:
            msg = f"refusing {container_id}: {exc}"
            raise UserSecretError(msg) from None
        held = (
            self.filter(container_id=container_id)
            .exclude(operator=operator)
            .values_list("operator__gitlab_handle", flat=True)
        )
        if holder := held.first():
            msg = f"{container_id} already belongs to {holder}, whose handle names the same container"
            raise UserSecretError(msg)
        if twin := self._same_handle_holder(operator):
            msg = f"{operator.gitlab_handle} and {twin} name the same secrets; only {twin} may hold them"
            raise UserSecretError(msg)
        return _Admission(operator, kind, label, container_id, fingerprint(value)), value

    def _same_handle_holder(self, operator: Operator) -> str:
        """Another operator whose handle names the same ids and who already holds a secret; empty when none."""
        mine = normalized_handle(operator.gitlab_handle)
        others = self.exclude(operator=operator).values_list("operator__gitlab_handle", flat=True).distinct()
        return next((other for other in others if normalized_handle(other) == mine), "")

    def _record(self, admission: "_Admission", version: str, *, by: str) -> "UserSecret":
        row, _created = self.update_or_create(
            container_id=admission.container_id,
            operator=admission.operator,
            defaults={
                "kind": admission.kind,
                "label": admission.label,
                "fingerprint": admission.fingerprint,
                "version": version,
                "state": UserSecret.State.ACTIVE,
                "removed_at": None,
                "plugged_by": by,
            },
        )
        return row

    @sensitive_variables("value")
    def rotate(self, operator: Operator, kind: str, value: str, *, label: str = "") -> "UserSecret | None":
        """Store a refreshed *value* in the operator's ACTIVE connection of *kind* and *label*, keeping its state.

        A connection that is absent or removed gets nothing, so a refresh that lands after a removal brings
        nothing back. The state is read under the row lock, and a removal that follows ends removed.
        """
        try:
            value = one_line_value(value)
        except SecretValueError as exc:
            msg = f"refusing a refreshed {kind} value for {operator.gitlab_handle}: {exc}"
            raise UserSecretError(msg) from None
        with transaction.atomic():
            row = (
                self.select_for_update()
                .filter(operator=operator, kind=kind, label=label, state=UserSecret.State.ACTIVE)
                .first()
            )
            if row is None:
                logger.info(
                    "a refreshed %s value of %s was dropped: no active connection", kind, operator.gitlab_handle
                )
                return None
            written = store_value(operator, kind, row.label, value)
            row.fingerprint, row.version = fingerprint(value), written.version
            row.save(update_fields=["fingerprint", "version", "updated"])
            return row


class UserSecret(models.Model):
    class State(models.TextChoices):
        ACTIVE = "active"
        REMOVED = "removed"

    operator = models.ForeignKey(Operator, on_delete=models.PROTECT, related_name="user_secrets")
    kind = models.CharField(max_length=16, choices=[(kind, kind) for kind in STORED_KINDS])
    label = models.CharField(max_length=64, blank=True, default="")
    container_id = models.CharField(max_length=255, unique=True)
    fingerprint = models.CharField(max_length=_FINGERPRINT_LENGTH)
    version = models.CharField(max_length=32, blank=True, default="")
    state = models.CharField(max_length=16, choices=State, default=State.ACTIVE)
    removed_at = models.DateTimeField(null=True, blank=True)
    plugged_by = models.CharField(max_length=255, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    objects = UserSecretManager()

    class Meta:
        ordering = ("kind", "label")
        constraints = (
            models.CheckConstraint(condition=Q(kind__in=STORED_KINDS), name="user_secret_known_kind"),
            models.CheckConstraint(
                condition=Q(kind__in=_LABELLED, label__gt="") | (~Q(kind__in=_LABELLED) & Q(label="")),
                name="user_secret_label_fits_kind",
            ),
        )

    def __str__(self) -> str:
        return f"{self.container_id} ({self.state})"

    def remove(self) -> None:
        """Mark the row removed, then overwrite the stored token: the writer has no delete, so it gets a marker."""
        from teatree.secret_writer.client import SecretWriterError

        self.state, self.removed_at = self.State.REMOVED, timezone.now()
        self.save(update_fields=["state", "removed_at", "updated"])
        if self.kind == CONSENT_KIND and self.operator.user_id is not None:
            OperatorGrant.objects.filter(user_id=self.operator.user_id, forge="gitlab").delete()
        try:
            store_value(self.operator, self.kind, self.label, REMOVED_VALUE)
        except SecretWriterError:
            logger.warning(
                "the stored %s of %s could not be overwritten at removal", self.kind, self.operator.gitlab_handle
            )
