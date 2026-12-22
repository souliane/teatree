"""The dashboard's two roles, held as Django groups and supplied by the operator registry."""

import enum

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, Group


class DashRole(enum.IntEnum):
    COLLABORATOR = 1
    ADMIN = 2

    @property
    def group(self) -> str:
        return self.name.lower()


def _assigned_role(user: AbstractBaseUser | AnonymousUser) -> DashRole | None:
    held = set(Group.objects.filter(user=user.pk).values_list("name", flat=True))
    return max((role for role in DashRole if role.group in held), default=None)


def dashboard_role_of(user: AbstractBaseUser | AnonymousUser) -> DashRole | None:
    """The highest role *user* holds: staff is admin, and so is membership of the ``admin`` group."""
    if not user.is_authenticated or not user.is_active:
        return None
    if getattr(user, "is_staff", False):
        return DashRole.ADMIN
    return _assigned_role(user)


def may_use_forge_account(user: AbstractBaseUser | AnonymousUser) -> bool:
    return (
        user.is_authenticated
        and user.is_active
        and (getattr(user, "is_superuser", False) or _assigned_role(user) is not None)
    )


def grant(user_id: int, role: DashRole | None) -> bool:
    """Make *role* the one role group the user holds, ``None`` taking them all; ``True`` when membership changed."""
    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        return False
    before = set(user.groups.filter(name__in=[each.group for each in DashRole]).values_list("name", flat=True))
    wanted = {role.group} if role is not None else set()
    if before == wanted:
        return False
    user.groups.remove(*Group.objects.filter(name__in=before - wanted))
    for name in wanted - before:
        user.groups.add(Group.objects.get_or_create(name=name)[0])
    return True
