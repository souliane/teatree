"""Per-user forge OAuth grants: the tokens live in the person's own secret, the row keeps only what is not secret."""

import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.db import models
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from teatree.core.models.on_behalf_consent import Consent, person_of
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import may_use_forge_account
from teatree.utils.consent_entry import approval_consent_entry
from teatree.utils.forge import FORGES
from teatree.utils.secrets import read_pass, secret_writable, write_pass

_FINGERPRINT_SALT = "teatree.core.operator_grant.tokens"
_FINGERPRINT_LENGTH = 16
#: The value this process stored last, per (user id, forge): it serves the reads until the mounted copy catches up.
_STORED_HERE: dict[tuple[int, str], str] = {}


def _fingerprint(value: str) -> str:
    return salted_hmac(_FINGERPRINT_SALT, value, algorithm="sha256").hexdigest()[:_FINGERPRINT_LENGTH]


def forget_stored_grants() -> None:
    _STORED_HERE.clear()


@dataclass(frozen=True, slots=True)
class OperatorGrantTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime
    refresh_expires_at: datetime | None = None
    scope: str = ""


class OperatorGrantUnreadableError(LookupError):
    """The stored consent is absent, or is not the one the row records (a newer one has not reached this process)."""

    def __init__(self, entry: str, *, absent: bool) -> None:
        why = "holds no value" if absent else "is not the newest one yet; try again in a few minutes"
        super().__init__(f"the approval consent {entry} {why}")
        self.absent = absent


def _forge_handle(user: AbstractBaseUser, forge: str) -> str:
    identity = OperatorIdentity.objects.filter(user=user, platform=forge).first()
    if identity is None:
        message = f"a grant requires the user's {forge} login"
        raise ValueError(message)
    return identity.handle


class OperatorGrantManager(models.Manager["OperatorGrant"]):
    @sensitive_variables("tokens", "payload")
    def store(self, *, user: AbstractBaseUser, forge: str, tokens: OperatorGrantTokens) -> "OperatorGrant":
        """Write the tokens as the person's own secret, then record what is not secret; a refused write stores none."""
        provider = forge.strip().casefold()
        if provider not in FORGES or not user.pk or not tokens.access_token or not tokens.refresh_token:
            message = "a grant requires a user, supported forge, access token, and refresh token"
            raise ValueError(message)
        payload = json.dumps({"access": tokens.access_token, "refresh": tokens.refresh_token}, separators=(",", ":"))
        write_pass(approval_consent_entry(provider, _forge_handle(user, provider)), payload)
        grant, _ = self.update_or_create(
            user=user,
            forge=provider,
            defaults={
                "fingerprint": _fingerprint(payload),
                "expires_at": tokens.expires_at,
                "refresh_expires_at": tokens.refresh_expires_at,
                "scope": tokens.scope,
                "refresh_requested_at": None,
            },
        )
        _STORED_HERE[user.pk, provider] = payload
        return grant


class OperatorGrant(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="oauth_grants")
    user_id: int
    forge = models.CharField(max_length=16)
    fingerprint = models.CharField(max_length=_FINGERPRINT_LENGTH, blank=True, default="")
    expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField(null=True, blank=True)
    refresh_requested_at = models.DateTimeField(null=True, editable=False)
    scope = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[OperatorGrantManager] = OperatorGrantManager()

    class Meta:
        db_table = "teatree_operator_grant"
        constraints: ClassVar = [models.UniqueConstraint(fields=["user", "forge"], name="unique_operator_user_forge")]

    def __str__(self) -> str:
        return f"operator-grant<{self.user_id}:{self.forge}>"

    @property
    def entry(self) -> str:
        return approval_consent_entry(self.forge, _forge_handle(self.user, self.forge))

    def writable(self) -> bool:
        """Whether a refreshed consent would be stored here, asked before GitLab spends the refresh token."""
        return secret_writable(self.entry)

    @sensitive_variables("value", "values")
    def reveal(self) -> OperatorGrantTokens:
        """The tokens of the consent this row records: the stored value, or the one this process stored last."""
        entry = self.entry
        value = read_pass(entry)
        if not hmac.compare_digest(_fingerprint(value), self.fingerprint):
            value = _STORED_HERE.get((self.user_id, self.forge), "")
            if not value or not hmac.compare_digest(_fingerprint(value), self.fingerprint):
                raise OperatorGrantUnreadableError(entry, absent=not read_pass(entry))
        values = json.loads(value)
        return OperatorGrantTokens(
            access_token=values["access"],
            refresh_token=values["refresh"],
            expires_at=self.expires_at,
            refresh_expires_at=self.refresh_expires_at,
            scope=self.scope,
        )

    def token_for(
        self, action: str, target: str, approver_id: str, *, tokens: OperatorGrantTokens, consent_id: int | None = None
    ) -> str:
        if action not in {"approve", "unapprove"} or not target or self.expires_at <= timezone.now():
            message = "operator grant cannot authorize this action"
            raise PermissionError(message)
        if self.forge == "gitlab" and "api" not in self.scope.replace(",", " ").split():
            message = "operator grant lacks the approval scope"
            raise PermissionError(message)
        try:
            identity_key = person_of(approver_id)
            identity = OperatorIdentity.objects.of(identity_key)
        except ValueError as exc:
            message = "operator grant identity is invalid"
            raise PermissionError(message) from exc
        if (
            identity is None
            or identity.user_id != self.user_id
            or not may_use_forge_account(identity.user)
            or identity.on(self.forge) is None
        ):
            message = "operator grant does not belong to the approver"
            raise PermissionError(message)
        if Consent.select(identity_key, target, action, consent_id=consent_id) is None:
            message = "operator grant has no consent for this target"
            raise PermissionError(message)
        return tokens.access_token
