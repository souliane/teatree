from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import ClassVar, override
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, models, transaction
from django.db.models.signals import post_delete
from django.utils import timezone

from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.utils.forge import FORGES

GOOGLE_PLATFORM = "google"
_PLATFORMS = FORGES | {GOOGLE_PLATFORM, "slack"}


def identity_key(platform: str, handle: str) -> str:
    platform = platform.strip().casefold()
    handle = handle.strip()
    if platform not in _PLATFORMS or not handle or ":" in handle:
        msg = "operator identity requires a supported platform and handle"
        raise ValueError(msg)
    return f"{platform}:{handle if platform == 'slack' else handle.casefold()}"


def canonical_operator_key(value: str) -> str:
    platform, separator, handle = value.partition(":")
    if not separator:
        msg = "operator identity requires platform:handle"
        raise ValueError(msg)
    return identity_key(platform, handle)


_verified: ContextVar[str] = ContextVar("teatree_verified_identity", default="")


@contextmanager
def verified_identity(key: str) -> Generator[None]:
    token = _verified.set(key)
    try:
        yield
    finally:
        _verified.reset(token)


def current_identity() -> str:
    return _verified.get()


def _is_at_domain(email: str, domain: str) -> bool:
    local, at, host = email.strip().casefold().rpartition("@")
    return bool(domain.strip()) and bool(local) and at == "@" and host == domain.strip().casefold()


@dataclass(frozen=True, slots=True)
class GoogleSignIn:
    """The verified claims of one Google sign-in."""

    email: str
    hosted_domain: str = ""
    email_verified: bool | None = None

    def may_sign_up(self, domain: str) -> bool:
        """At *domain* by its address and its hosted-domain claim, and not marked unverified."""
        wanted = domain.strip().casefold()
        return (
            _is_at_domain(self.email, wanted)
            and self.hosted_domain.strip().casefold() == wanted
            and self.email_verified is not False
        )


def _deactivated_user() -> models.Model:
    return get_user_model().objects.create_user(username=f"{GOOGLE_PLATFORM}-removed-{uuid4().hex}", is_active=False)


class OperatorIdentityQuerySet(models.QuerySet["OperatorIdentity"]):
    def active(self) -> "OperatorIdentityQuerySet":
        return self.filter(user__is_active=True)

    def of(self, identity: str, *, active: bool = False) -> "OperatorIdentity | None":
        """The registered row *identity* names; the caller's own filters say who counts. Raises on an invalid key."""
        platform, handle = canonical_operator_key(identity).split(":", 1)
        rows = self.select_related("user").filter(platform=platform, handle=handle)
        if active:
            rows = rows.filter(user__is_active=True)
        return rows.first()

    def admins(self) -> "OperatorIdentityQuerySet":
        """The identities of the people whose dashboard role is admin."""
        people = get_user_model().objects.filter(pk__in=self.values("user_id"))
        return self.filter(user__in=[person.pk for person in people if dashboard_role_of(person) is DashRole.ADMIN])

    def names_an_admin(self, platform: str, handle: str) -> bool:
        """Whether exactly *handle* on exactly *platform* is an active admin's own; no other platform's handle is."""
        try:
            row = self.of(f"{platform}:{handle}", active=True)
        except ValueError:
            return False
        return row is not None and dashboard_role_of(row.user) is DashRole.ADMIN

    def may_authorize(self, identity: str) -> bool:
        """Whether *identity* is an active admin's key. Before an admin is registered nobody authorizes."""
        try:
            return self.admins().of(identity, active=True) is not None
        except ValueError:
            return False

    def forge_handles(self) -> list[str]:
        """The distinct forge handles of the rows, in registration order."""
        return list(dict.fromkeys(self.filter(platform__in=FORGES).order_by("pk").values_list("handle", flat=True)))

    def person_key(self, identity: str) -> str:
        """The forge key of the registered person *identity* belongs to; empty for anyone not registered."""
        try:
            row = self.of(identity)
        except ValueError:
            return ""
        forge = row.on("gitlab") if row is not None else None
        return forge.key if forge is not None else ""

    def person_of_user(self, user_id: int | None) -> str:
        """The person a dashboard sign-in is: their forge key, else a key they registered; empty for nobody."""
        row = self.filter(user=user_id).order_by("pk").first() if user_id is not None else None
        return "" if row is None else self.person_key(row.key) or row.key

    def signed_in(self, sign_in: GoogleSignIn, *, signup_domain: str) -> "OperatorIdentity | None":
        """The active person a Google account is, the one answer to who a signed-in email is.

        An account :meth:`GoogleSignIn.may_sign_up` admits at *signup_domain*, with no row, is registered on first use
        as a plain user with no password and no right but the colleague's; a deactivated, removed or replaced address
        stays refused and is never registered again.
        """
        try:
            known = self.of(f"{GOOGLE_PLATFORM}:{sign_in.email}")
        except ValueError:
            return None
        if known is None and sign_in.may_sign_up(signup_domain):
            known = self._register_google(sign_in.email.strip().casefold())
        return known if known is not None and known.user.is_active else None

    def _register_google(self, email: str) -> "OperatorIdentity | None":
        try:
            with transaction.atomic():
                user = get_user_model().objects.create_user(username=f"{GOOGLE_PLATFORM}-{email}")
                return self.create(user=user, platform=GOOGLE_PLATFORM, handle=email)
        except (IntegrityError, DataError):
            return self.of(f"{GOOGLE_PLATFORM}:{email}")

    def slack_handle_of(self, identity: str) -> str:
        """The Slack handle of the active person *identity* names; empty when none is registered."""
        try:
            row = self.active().of(identity)
        except ValueError:
            return ""
        slack = None if row is None else row.on("slack")
        return slack.handle if slack is not None else ""

    def slack_handle_of_task_requester(self, task_id: int) -> str:
        """The Slack handle of the person who asked for *task_id*'s ticket; empty when nobody did."""
        task_model = apps.get_model("core", "Task")
        requester = task_model.objects.filter(pk=task_id).values_list("ticket__requested_by", flat=True).first()
        return self.slack_handle_of(requester) if requester else ""

    def same_person(self, identity: str, other: str) -> bool:
        """Whether two keys name one registered, active person; a key nobody registered or deactivated names no one."""
        key = self.active().person_key(identity)
        return bool(key) and key == self.active().person_key(other)


class OperatorIdentity(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="operator_identities")
    platform = models.CharField(max_length=16)
    handle = models.CharField(max_length=160)
    external_id = models.CharField(max_length=160, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    objects = OperatorIdentityQuerySet.as_manager()

    class Meta:
        db_table = "teatree_operator_identity"
        verbose_name_plural = "operator identities"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["platform", "handle"], name="unique_operator_platform_handle"),
            models.UniqueConstraint(
                fields=["platform", "external_id"],
                condition=~models.Q(external_id=""),
                name="unique_operator_platform_external_id",
            ),
        ]

    def __str__(self) -> str:
        return self.key

    @override
    def save(
        self,
        force_insert: bool = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        self.platform, self.handle = identity_key(self.platform, self.handle).split(":", 1)
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)

    def clean(self) -> None:
        try:
            identity_key(self.platform, self.handle)
        except ValueError as exc:
            raise ValidationError({"platform": str(exc)}) from exc

    @property
    def key(self) -> str:
        return identity_key(self.platform, self.handle)

    def deactivate(self) -> None:
        """Move this row onto a new deactivated user, so signing in with its address is refused."""
        self.user = _deactivated_user()
        self.save(update_fields=["user"])

    def bind_account(self, *, external_id: str, handle: str) -> None:
        """Know the account by its id from now on; a login that changed takes the person's records with it."""
        old_key, new_key = self.key, identity_key(self.platform, handle)
        if old_key != new_key:
            for model, field in (
                ("Ticket", "requested_by"),
                ("OnBehalfApproval", "approver_id"),
                ("OnBehalfAudit", "approver_id"),
            ):
                apps.get_model("core", model).objects.filter(**{field: old_key}).update(**{field: new_key})
        self.handle = handle
        self.external_id = external_id
        self.save(update_fields=["handle", "external_id"])

    def on(self, platform: str) -> "OperatorIdentity | None":
        """The same person's row on *platform*, whatever its owner's state."""
        return OperatorIdentity.objects.filter(user_id=self.user_id, platform=platform).first()


class PersonAttributedModel(models.Model):
    person = models.CharField(max_length=180, blank=True, default="", db_index=True)

    class Meta:
        abstract = True

    @override
    def save(
        self,
        force_insert: bool = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        self.person = self.person or OperatorIdentity.objects.person_key(current_identity())
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)


def _keep_a_deactivated_google_record(*, instance: OperatorIdentity, **_kwargs: object) -> None:
    """A removed Google address keeps a row on a deactivated user, so signing in with it is refused."""
    if instance.platform != GOOGLE_PLATFORM:
        return
    if OperatorIdentity.objects.filter(platform=GOOGLE_PLATFORM, handle=instance.handle).exists():
        return
    OperatorIdentity.objects.create(user=_deactivated_user(), platform=GOOGLE_PLATFORM, handle=instance.handle)


post_delete.connect(_keep_a_deactivated_google_record, sender=OperatorIdentity, dispatch_uid="keep-deactivated-google")
