from typing import TYPE_CHECKING, override

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models.functions import Lower
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from teatree.core.operator_auth.dashboard_roles import DashRole, grant
from teatree.operators.operator_handle import canonical_handle
from teatree.types import AskerLevel

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser


class OperatorRole(models.TextChoices):
    ADMIN = "admin"
    COLLABORATOR = "collaborator"


class OperatorRoleError(ValueError):
    pass


class OperatorManager(models.Manager["Operator"]):
    def admins(self, *, include_inactive: bool = False) -> models.QuerySet["Operator"]:
        rows = self.filter(role=OperatorRole.ADMIN)
        return rows if include_inactive else rows.filter(active=True)

    def level_of(self, *, gitlab_handle: str = "", slack_id: str = "") -> AskerLevel:
        """The one answer to who a person is, for every surface that knows them by a handle or a Slack id."""
        if gitlab_handle.strip():
            rows = self.filter(active=True, gitlab_handle__iexact=canonical_handle(gitlab_handle))
        elif slack_id.strip():
            rows = self.filter(active=True, slack_id=slack_id.strip())
        else:
            return AskerLevel.UNKNOWN
        role = rows.values_list("role", flat=True).first()
        if role is None:
            return AskerLevel.UNKNOWN
        return AskerLevel.ADMIN if role == OperatorRole.ADMIN else AskerLevel.COLLEAGUE

    def admin_handles(self) -> tuple[str, ...]:
        return tuple(sorted(self.admins().values_list("gitlab_handle", flat=True), key=canonical_handle))

    def admin_slack_ids(self) -> frozenset[str]:
        return frozenset(self.admins().exclude(slack_id="").values_list("slack_id", flat=True))

    def admin_with_slack_id(self, slack_id: str) -> "Operator | None":
        return self.admins().filter(slack_id=slack_id).first() if slack_id else None

    def admin_with_gitlab_handle(self, handle: str) -> "Operator | None":
        return self.admins().filter(gitlab_handle__iexact=canonical_handle(handle)).first() if handle else None

    def named_admin(self, handle: str = "", *, use_merge_pool_holder: bool = True) -> "Operator":
        """The admin a command line acts for: the one it names, else the only one or the merge pool's holder."""
        admins = list(self.admins())
        if handle:
            named = [row for row in admins if canonical_handle(row.gitlab_handle) == canonical_handle(handle)]
            if not named:
                msg = f"{handle} is not an active admin"
                raise OperatorRoleError(msg)
            return named[0]
        if not admins:
            msg = "no active admin is registered"
            raise OperatorRoleError(msg)
        if len(admins) == 1:
            return admins[0]
        if not use_merge_pool_holder:
            msg = "several admins are active; name the requester with --asker"
            raise OperatorRoleError(msg)
        holders = [row for row in admins if row.holds_merge_pool]
        if not holders:
            msg = "several admins are active and none holds the merge pool, so the one who asked must be named"
            raise OperatorRoleError(msg)
        return holders[0]

    def merge_account_handle(self) -> str:
        holder = self.admins().filter(holds_merge_pool=True).values_list("gitlab_handle", flat=True).first()
        return holder or ""

    def hand_merge_pool(self, handle: str, *, by: str) -> str:
        """Make the active admin *handle* the one whose own token pool merges in an admin's name."""
        self._acting_admin(by)
        row = self.admin_with_gitlab_handle(handle)
        if row is None:
            msg = f"{handle} is not an active admin, and only an admin holds the merge pool"
            raise OperatorRoleError(msg)
        with transaction.atomic():
            self.filter(holds_merge_pool=True).exclude(pk=row.pk).update(holds_merge_pool=False)
            self.filter(pk=row.pk).update(holds_merge_pool=True)
        return f"{row.gitlab_handle} holds the merge pool"

    def _acting_admin(self, by: str) -> "Operator":
        if not by.strip():
            msg = "the one who changes a role is not an active admin: name one with --by"
            raise OperatorRoleError(msg)
        return self.named_admin(by)

    def check_role_change(self, handle: str, role: str, *, by: str) -> tuple["Operator", "Operator"]:
        """Refuse a role change set_role would refuse; return the row and the acting admin."""
        actor = self._acting_admin(by)
        if role not in OperatorRole.values:
            msg = f"{role!r} is not a role; the roles are {', '.join(OperatorRole.values)}"
            raise OperatorRoleError(msg)
        row = self.filter(active=True, gitlab_handle__iexact=handle.strip()).first()
        if row is None:
            msg = f"no active registry row has the handle {handle!r}"
            raise OperatorRoleError(msg)
        if row.role != role and row.holds_merge_pool:
            msg = f"{row.gitlab_handle} holds the merge pool, so merges in an admin's name need this row to stay admin"
            raise OperatorRoleError(msg)
        return row, actor

    def create_first_admin(self, handle: str, *, slack_id: str = "") -> None:
        self.create(gitlab_handle=handle, slack_id=slack_id, role=OperatorRole.ADMIN)
        self.give_merge_pool_to_only_admin()

    def give_merge_pool_to_only_admin(self) -> str:
        """The only active admin takes the merge pool from whichever row held it; '' when nothing changed."""
        with transaction.atomic():
            locked = list(
                self.filter(models.Q(role=OperatorRole.ADMIN) | models.Q(holds_merge_pool=True))
                .select_for_update()
                .order_by("pk")
            )
            admins = list(self.admins())
            if len(admins) != 1 or admins[0].holds_merge_pool:
                return ""
            only = admins[0]
            former = [row for row in locked if row.holds_merge_pool]
            self.filter(pk__in=[row.pk for row in former]).update(holds_merge_pool=False)
            self.filter(pk=only.pk).update(holds_merge_pool=True)
        taken = f", taken from {former[0].gitlab_handle}" if former else ""
        return f"{only.gitlab_handle} is the only active admin and now holds the merge pool{taken}"

    def set_role(self, handle: str, role: str, *, by: str, where: str) -> str:
        row, actor = self.check_role_change(handle, role, by=by)
        if row.role == role:
            return f"{row.gitlab_handle} is already {role}"
        row.role = role
        row.role_changed_by, row.role_changed_at, row.role_changed_from = actor.gitlab_handle, timezone.now(), where
        row.save(update_fields=["role", "role_changed_by", "role_changed_at", "role_changed_from"])
        return f"{row.gitlab_handle} is now {role}, changed by {actor.gitlab_handle}"

    def active_handles(self) -> tuple[str, ...]:
        rows = self.filter(active=True).values_list("role", "gitlab_handle")
        ordered = sorted(rows, key=lambda row: (row[0] != OperatorRole.ADMIN, canonical_handle(row[1])))
        return tuple(handle for _, handle in ordered)

    def card_recipient(self, handle: str, *, owner_id: str) -> str:
        recipient = (
            self.filter(active=True, gitlab_handle__iexact=canonical_handle(handle))
            .exclude(slack_id="")
            .values_list("slack_id", flat=True)
            .first()
        )
        return recipient or owner_id

    def missing_slack_ids(self) -> list[str]:
        missing = self.filter(active=True, slack_id="").values_list("gitlab_handle", flat=True)
        return sorted(missing, key=canonical_handle)


class Operator(models.Model):
    gitlab_handle = models.CharField(max_length=255)
    slack_id = models.CharField(max_length=32, blank=False, default="")
    role = models.CharField(max_length=16, choices=OperatorRole, default=OperatorRole.COLLABORATOR)
    holds_merge_pool = models.BooleanField(
        default=False,
        help_text="The one admin whose own token pool the forge writer holds; merges in an admin's name use it.",
    )
    role_changed_by = models.CharField(max_length=255, blank=True, default="", editable=False)
    role_changed_at = models.DateTimeField(null=True, blank=True, editable=False)
    role_changed_from = models.CharField(max_length=255, blank=True, default="", editable=False)
    team = models.CharField(max_length=64, blank=True, default="")
    cap = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Reserved for the per-operator ticket cap; nothing reads it yet."
    )
    active = models.BooleanField(default=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="operator",
        help_text="The user this person signs in as; `operators invite` sets it.",
    )

    objects = OperatorManager()

    if TYPE_CHECKING:
        user_id: int | None

    class Meta:
        constraints = (
            models.UniqueConstraint(Lower("gitlab_handle"), name="unique_operator_gitlab_handle"),
            models.UniqueConstraint(
                fields=["holds_merge_pool"],
                condition=models.Q(holds_merge_pool=True),
                name="one_merge_pool_holder",
            ),
        )

    def __str__(self) -> str:
        return f"{self.gitlab_handle} ({self.role})"

    @override
    def save(self, *args: object, **kwargs: object) -> None:
        moved_from = (
            type(self).objects.filter(pk=self.pk).values_list("user_id", flat=True).first() if self.pk else None
        )
        super().save(*args, **kwargs)  # ty: ignore[invalid-argument-type]
        if moved_from is not None and moved_from != self.user_id:
            _match_site_access(moved_from)
        self.sync_site_access()

    def sync_site_access(self) -> bool:
        """Only an active admin's user may use the admin site and the dashboard; True when the flag changed."""
        return self.user_id is not None and _match_site_access(self.user_id)


def unsaved_site_admin(username: str) -> "AbstractUser":
    """A page rendered in process sees an admin who is never saved, so no person gains site access."""
    return get_user_model()(username=username, is_active=True, is_staff=True, is_superuser=True)


def users_without_site_access() -> "models.QuerySet[AbstractUser]":
    return get_user_model().objects.filter(is_staff=False, is_superuser=False)


def _match_site_access(user_id: int) -> bool:
    row = Operator.objects.filter(user_id=user_id, active=True).first()
    may = row is not None and row.role == OperatorRole.ADMIN
    staff_changed = bool(get_user_model().objects.filter(pk=user_id).exclude(is_staff=may).update(is_staff=may))
    return grant(user_id, None if row is None else DashRole[row.role.upper()]) or staff_changed


@receiver(post_delete, sender=Operator, dispatch_uid="operator_row_deleted_takes_site_access")
def _deleted_row_takes_site_access(*, instance: Operator, **_: object) -> None:
    if instance.user_id is not None:
        _match_site_access(instance.user_id)
