"""Refresh a person's approval grant and retain a returned rotation until it is stored."""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from threading import Lock
from typing import TYPE_CHECKING

import httpx
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from teatree.core.models.operator_grant import OperatorGrant, OperatorGrantTokens, OperatorGrantUnreadableError
from teatree.core.operator_auth.dashboard_roles import may_use_forge_account
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.utils.mounted_secrets import mount_directory
from teatree.utils.secrets import SecretStoreError

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

logger = logging.getLogger(__name__)
_REFRESH_SKEW = timedelta(minutes=1)
_REQUEST_LIFETIME = timedelta(minutes=10)


class OperatorOAuthUnavailableError(RuntimeError):
    def __init__(self, forge: str, why: str = "") -> None:
        reason = f" ({why})" if why else ""
        path = reverse("operator-oauth-approvals", args=[forge])
        super().__init__(
            f"operator {forge} grant unavailable{reason}; open {path} or run `t3 login {forge} --approvals`"
        )


class OperatorGrantSyncingError(OperatorOAuthUnavailableError):
    def __init__(self, forge: str, cause: OperatorGrantUnreadableError) -> None:
        RuntimeError.__init__(self, f"operator {forge} grant: {cause}")


class OperatorGrantRenewingError(OperatorOAuthUnavailableError):
    def __init__(self) -> None:
        RuntimeError.__init__(self, "the dashboard is renewing your GitLab approval grant; retry in a few minutes")


def _revealed(grant: OperatorGrant) -> OperatorGrantTokens:
    try:
        return grant.reveal()
    except OperatorGrantUnreadableError as exc:
        if exc.absent:
            raise OperatorOAuthUnavailableError(grant.forge, str(exc)) from exc
        raise OperatorGrantSyncingError(grant.forge, exc) from exc
    except (SecretStoreError, ValueError, KeyError, TypeError) as exc:
        raise OperatorOAuthUnavailableError(grant.forge, "the stored consent could not be read") from exc


def _request_dashboard_refresh(grant: OperatorGrant) -> bool:
    if grant.forge != "gitlab" or os.environ.get(ROLE_SETTING) != Role.MCP or mount_directory() is None:
        return False
    now = timezone.now()
    OperatorGrant.objects.filter(pk=grant.pk, fingerprint=grant.fingerprint).filter(
        Q(refresh_requested_at__isnull=True) | Q(refresh_requested_at__lt=now - _REQUEST_LIFETIME)
    ).update(refresh_requested_at=now)
    return True


def _refresh_was_revoked(error: Exception) -> bool:
    cause = error.__cause__
    if not isinstance(cause, httpx.HTTPStatusError) or cause.response.status_code != httpx.codes.BAD_REQUEST:
        return False
    try:
        payload = cause.response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == "invalid_grant"


@dataclass(frozen=True, slots=True)
class _Rotation:
    fingerprint: str
    tokens: OperatorGrantTokens = field(repr=False)


class GrantRenewal:
    def __init__(self, exchange: Callable[[str, str], OperatorGrantTokens]) -> None:
        self._exchange = exchange
        self._pending: dict[int, _Rotation] = {}
        self._lock = Lock()

    def fresh(self, user: "AbstractBaseUser", forge: str) -> tuple[OperatorGrant, OperatorGrantTokens]:
        with self._lock:
            grant = OperatorGrant.objects.filter(user=user, forge=forge).first()
            if grant is None:
                raise OperatorOAuthUnavailableError(forge)
            if (rotation := self._pending.get(grant.pk)) is not None:
                if rotation.fingerprint == grant.fingerprint:
                    return self._persist(grant, rotation.tokens)
                self._pending.pop(grant.pk)
            tokens = _revealed(grant)
            if grant.expires_at > timezone.now() + _REFRESH_SKEW:
                return grant, tokens
            return self._rotate(grant, tokens)

    def _rotate(self, grant: OperatorGrant, tokens: OperatorGrantTokens) -> tuple[OperatorGrant, OperatorGrantTokens]:
        if grant.refresh_expires_at is not None and grant.refresh_expires_at <= timezone.now():
            raise OperatorOAuthUnavailableError(grant.forge)
        if not grant.writable():
            if _request_dashboard_refresh(grant):
                raise OperatorGrantRenewingError
            raise OperatorOAuthUnavailableError(grant.forge, "a refreshed consent cannot be stored from this process")
        try:
            refreshed = self._exchange(grant.forge, tokens.refresh_token)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError) as exc:
            latest = OperatorGrant.objects.filter(pk=grant.pk).first()
            if latest is not None and latest.fingerprint != grant.fingerprint:
                return latest, _revealed(latest)
            raise OperatorOAuthUnavailableError(grant.forge) from exc
        if not refreshed.refresh_token:
            raise OperatorOAuthUnavailableError(grant.forge, "the forge returned no replacement refresh grant")
        if not refreshed.scope:
            refreshed = replace(refreshed, scope=tokens.scope)
        self._pending[grant.pk] = _Rotation(grant.fingerprint, refreshed)
        return self._persist(grant, refreshed)

    def _persist(self, grant: OperatorGrant, tokens: OperatorGrantTokens) -> tuple[OperatorGrant, OperatorGrantTokens]:
        with transaction.atomic():
            current = OperatorGrant.objects.select_for_update().filter(pk=grant.pk).first()
            if current is None or not may_use_forge_account(current.user):
                self._pending.pop(grant.pk, None)
                raise OperatorOAuthUnavailableError(grant.forge, "the consent was removed")
            if current.fingerprint != grant.fingerprint:
                self._pending.pop(grant.pk, None)
                return current, _revealed(current)
            try:
                stored = OperatorGrant.objects.store(user=current.user, forge=current.forge, tokens=tokens)
            except ValueError as error:
                self._pending.pop(grant.pk, None)
                raise OperatorOAuthUnavailableError(grant.forge, "the approval grant could not be stored") from error
        self._pending.pop(grant.pk, None)
        return stored, tokens

    def refresh_due(self) -> None:
        now = timezone.now()
        with self._lock:
            pending = tuple(self._pending)
        requested = Q(
            refresh_requested_at__gte=now - _REQUEST_LIFETIME,
            expires_at__lte=now + _REFRESH_SKEW,
        ) & (Q(refresh_expires_at__isnull=True) | Q(refresh_expires_at__gt=now))
        grants = OperatorGrant.objects.filter(Q(pk__in=pending) | requested, forge="gitlab").select_related("user")
        for grant in grants.order_by("refresh_requested_at", "pk").iterator():
            self._service(grant)

    def _service(self, grant: OperatorGrant) -> None:
        if not may_use_forge_account(grant.user):
            with self._lock:
                self._pending.pop(grant.pk, None)
            return
        try:
            self.fresh(grant.user, grant.forge)
        except (OperatorOAuthUnavailableError, SecretStoreError) as error:
            if _refresh_was_revoked(error):
                OperatorGrant.objects.filter(pk=grant.pk, fingerprint=grant.fingerprint).update(
                    refresh_requested_at=None, refresh_expires_at=timezone.now()
                )
            logger.warning("GitLab approval grant %s could not be renewed (%s)", grant.pk, type(error).__name__)
