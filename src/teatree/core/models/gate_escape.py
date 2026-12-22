from datetime import timedelta
from typing import ClassVar, cast

from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.hooks.gate_escape import (
    PRESSURE_REFUSED_GATES,
    EscapePolicy,
    emergency_refusal,
    policy_for,
    pressure_refusal,
)
from teatree.hooks.grant_carve_out import carve_out_reason


class GateEscapeError(ValueError):
    pass


class GateEscapeManager(models.Manager["GateEscape"]):
    @staticmethod
    def _scope_fields(scope: EscapeScope) -> dict[str, str]:
        if not all(
            (scope.gate, scope.reason.strip(), scope.actor, scope.subject, scope.action_digest, scope.session_id)
        ):
            message = "Gate escape scope is incomplete"
            raise GateEscapeError(message)
        return {
            "gate": scope.gate,
            "actor": scope.actor,
            "subject": scope.subject,
            "head": scope.head,
            "action_digest": scope.action_digest,
            "session_id": scope.session_id,
        }

    @staticmethod
    def _factory_is_red() -> bool:
        read_health = import_string("teatree.core.factory.operational_health.read_health")
        return str(read_health().automatic_status) == "red"

    def _refusal(self, scope: EscapeScope) -> str | None:
        refusal = pressure_refusal(scope.gate, scope.reason)
        if refusal is None and scope.gate in PRESSURE_REFUSED_GATES:
            refusal = emergency_refusal(scope.gate, emergency=self._factory_is_red())
        return refusal

    def record_agent(self, scope: EscapeScope) -> "GateEscape":
        if policy_for(scope.gate) is not EscapePolicy.AUDITED:
            message = "This gate does not accept agent escapes"
            raise GateEscapeError(message)
        if (refusal := self._refusal(scope)) is not None:
            raise GateEscapeError(refusal)
        fields = self._scope_fields(scope)
        now = timezone.now()
        try:
            with transaction.atomic():
                return self.create(
                    **fields,
                    reason=scope.reason.strip(),
                    issuer_kind=GateEscape.Issuer.AGENT,
                    issuer_id=scope.actor,
                    call_id=scope.call_id,
                    issued_at=now,
                    expires_at=now + timedelta(minutes=5),
                    recorded_at=now,
                )
        except IntegrityError as exc:
            message = "Gate escape was already used for this action"
            raise GateEscapeError(message) from exc

    def record_grant(self, scope: EscapeScope, grant_id: int) -> "GateEscape":
        grant = OwnerGrant.objects.filter(pk=grant_id).first()
        if grant is None:
            message = f"owner grant {grant_id} does not exist"
            raise GateEscapeError(message)
        subjects = cast("list[str]", get_resolver("path_subjects")(scope.subject))
        if not grant.covers(scope.gate, subjects):
            message = f"owner grant {grant_id} does not cover gate {scope.gate} on this subject"
            raise GateEscapeError(message)
        if (carve_out := carve_out_reason(scope.excerpt)) is not None:
            raise GateEscapeError(carve_out)
        fields = self._scope_fields(scope)
        now = timezone.now()
        try:
            with transaction.atomic():
                row = self.create(
                    **fields,
                    reason=scope.reason.strip(),
                    issuer_kind=GateEscape.Issuer.GRANT,
                    issuer_id=f"grant:{grant.pk}",
                    grant=grant,
                    call_id=scope.call_id,
                    issued_at=now,
                    expires_at=now + timedelta(minutes=5),
                    recorded_at=now,
                )
                OwnerGrantUse.objects.create(
                    grant=grant,
                    gate=scope.gate,
                    actor=scope.actor,
                    subject=subjects[0] if subjects else scope.subject,
                    verified=grant.quote_found,
                )
                return row
        except IntegrityError as exc:
            message = "Gate escape was already used for this action"
            raise GateEscapeError(message) from exc

    def grant_human(self, scope: EscapeScope, *, issuer_id: str, ttl: timedelta) -> "GateEscape":
        if policy_for(scope.gate) is not EscapePolicy.HUMAN_ONLY:
            message = "This gate does not accept human grants"
            raise GateEscapeError(message)
        if not issuer_id.strip() or is_non_reviewer_role(issuer_id) or issuer_id == scope.actor:
            message = "Gate escape issuer must be the independent owner"
            raise GateEscapeError(message)
        if ttl <= timedelta(0):
            message = "Gate escape expiry must be in the future"
            raise GateEscapeError(message)
        fields = self._scope_fields(scope)
        now = timezone.now()
        try:
            with transaction.atomic():
                return self.create(
                    **fields,
                    reason=scope.reason.strip(),
                    issuer_kind=GateEscape.Issuer.HUMAN,
                    issuer_id=issuer_id,
                    call_id="",
                    issued_at=now,
                    expires_at=now + ttl,
                )
        except IntegrityError as exc:
            message = "Gate escape grant already exists for this action"
            raise GateEscapeError(message) from exc

    def consume_human(self, scope: EscapeScope) -> "GateEscape | None":
        fields = self._scope_fields(scope)
        now = timezone.now()
        with transaction.atomic():
            row = (
                self.filter(
                    **fields,
                    issuer_kind=GateEscape.Issuer.HUMAN,
                    issued_at__lte=now,
                    expires_at__gt=now,
                    recorded_at__isnull=True,
                )
                .select_for_update()
                .first()
            )
            if row is None:
                return None
            row.call_id = scope.call_id
            row.recorded_at = now
            row.save(update_fields=["call_id", "recorded_at"])
            return row

    def release_human(self, escape: "GateEscape") -> None:
        self.filter(pk=escape.pk, recorded_at=escape.recorded_at).update(recorded_at=None)


class GateEscape(models.Model):
    class Issuer(models.TextChoices):
        AGENT = "agent", "Agent"
        HUMAN = "human", "Human"
        GRANT = "grant", "Owner grant"

    gate = models.CharField(max_length=80)
    reason = models.TextField()
    actor = models.CharField(max_length=255)
    issuer_kind = models.CharField(max_length=8, choices=Issuer.choices)
    issuer_id = models.CharField(max_length=255)
    grant = models.ForeignKey(OwnerGrant, null=True, blank=True, on_delete=models.PROTECT, related_name="escapes")
    subject = models.CharField(max_length=1024)
    head = models.CharField(max_length=64, blank=True)
    action_digest = models.CharField(max_length=64)
    session_id = models.CharField(max_length=255)
    call_id = models.CharField(max_length=255, blank=True)
    issued_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    recorded_at = models.DateTimeField(null=True, blank=True)

    objects = GateEscapeManager()

    class Meta:
        db_table = "teatree_gate_escape"
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("gate", "actor", "subject", "head", "action_digest", "session_id", "call_id"),
                name="uniq_gate_escape_action",
            )
        ]

    def __str__(self) -> str:
        return f"gate-escape<{self.gate}:{self.session_id}>"
