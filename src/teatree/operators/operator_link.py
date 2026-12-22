from collections import defaultdict
from dataclasses import dataclass
from typing import Self

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import AbstractUser
from django.db import transaction
from django.db.models import QuerySet

from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.models import OnBehalfApproval, OnBehalfAudit, OperatorIdentity, Ticket
from teatree.core.models.operator_identity import GOOGLE_PLATFORM
from teatree.core.overlay_loader import get_overlay
from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator
from teatree.ops.models.operator import users_without_site_access
from teatree.seam_default.credentials import FACTORY_OVERLAY

_GITLAB = "gitlab"
_GITHUB = "github"
_FORGE_NAMES = {_GITLAB: "GitLab", _GITHUB: "GitHub"}
_SLACK = "slack"


class OperatorInviteError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Instance:
    """What decides which identities a person needs: the one forge the instance names, and whether it has a chat."""

    forge: str
    chat: bool

    @classmethod
    def read(cls) -> Self:
        config = get_overlay(FACTORY_OVERLAY).config
        return cls(config.code_host.strip(), OwnerMessagingTransport.chat_is_set_up())


@dataclass(frozen=True, slots=True)
class Invitation:
    handle: str
    user: AbstractUser
    changes: tuple[str, ...]

    @property
    def summary(self) -> str:
        what = "; ".join(self.changes) or "already linked"
        return f"invited {self.handle} (user {self.user.get_username()}): {what}"


@dataclass(frozen=True, slots=True)
class LinkGaps:
    rows: tuple[str, ...]
    users: tuple[str, ...]


def invite(handle: str, *, google_email: str = "") -> Invitation:
    row = invitable_row(handle)
    with transaction.atomic():
        user, changes = _user_for(row)
        changes += _make_an_operator_without_a_password(user)
        changes += _link_row_to(row, user)
        if row.sync_site_access():
            changes.append("matched admin-site access to the registry role")
        changes += _hold_forge_login(user, _GITLAB, row.gitlab_handle)
        if _Instance.read().forge == _GITHUB:
            changes += _hold_forge_login(user, _GITHUB, row.gitlab_handle)
        if slack_id := row.slack_id.strip():
            changes += _hold_slack_identity(user, slack_id)
        if google_email.strip():
            changes += _hold_google_identity(user, google_email.strip().casefold())
    return Invitation(row.gitlab_handle, user, tuple(changes))


def link_gaps() -> LinkGaps:
    rows = sorted(Operator.objects.filter(active=True), key=lambda each: canonical_handle(each.gitlab_handle))
    chat = _Instance.read().chat
    gitlab_users: set[int] = set()
    slack_ids: defaultdict[int, set[str]] = defaultdict(set)
    for user_id, platform, handle in OperatorIdentity.objects.filter(platform__in=(_GITLAB, _SLACK)).values_list(
        "user_id", "platform", "handle"
    ):
        if platform == _GITLAB:
            gitlab_users.add(user_id)
        else:
            slack_ids[user_id].add(handle)
    unlinked = []
    for row in rows:
        if row.user_id is None:
            unlinked.append(f"{row.gitlab_handle} (no user)")
        elif row.user_id not in gitlab_users:
            unlinked.append(f"{row.gitlab_handle} (no GitLab identity)")
        elif (chat or row.slack_id.strip()) and row.slack_id.strip() not in slack_ids[row.user_id]:
            unlinked.append(f"{row.gitlab_handle} (no Slack identity)")
        elif len(slack_ids[row.user_id]) > 1:
            unlinked.append(f"{row.gitlab_handle} (a Slack identity besides the registry id)")
    seatless = (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(pk__in=_users_with_an_active_row())
        .exclude(pk__in=_registered_by_signing_in())
    )
    return LinkGaps(tuple(unlinked), tuple(seatless.order_by("username").values_list("username", flat=True)))


def registry_ends_sign_in(user: AbstractUser) -> bool:
    return not _users_with_an_active_row().filter(pk=user.pk).exists() and _is_governed_by_the_registry(user)


def _users_with_an_active_row() -> QuerySet[AbstractUser]:
    return get_user_model().objects.filter(operator__active=True)


def _is_governed_by_the_registry(user: AbstractUser) -> bool:
    return _holds_a_gitlab_identity(user) or Operator.objects.filter(user=user).exists()


def invitable_row(handle: str) -> Operator:
    row = Operator.objects.filter(gitlab_handle__iexact=handle.strip()).first()
    if row is None:
        msg = f"no registry row for {handle}; add it to the operator registry first"
        raise OperatorInviteError(msg)
    if not row.active:
        msg = f"registry row {row.gitlab_handle} is inactive"
        raise OperatorInviteError(msg)
    if not row.slack_id.strip() and _Instance.read().chat:
        msg = f"registry row {row.gitlab_handle} has no Slack id; set it first"
        raise OperatorInviteError(msg)
    return row


def _identity(platform: str, handle: str) -> OperatorIdentity | None:
    return OperatorIdentity.objects.filter(platform=platform, handle=handle).select_related("user").first()


def _holds_a_gitlab_identity(user: AbstractUser) -> bool:
    return OperatorIdentity.objects.filter(user=user, platform=_GITLAB).exists()


def _user_for(row: Operator) -> tuple[AbstractUser, list[str]]:
    if row.user is not None:
        return row.user, []
    username = canonical_handle(row.gitlab_handle)
    named = _identity(_GITLAB, username)
    if named is not None:
        return named.user, []
    user, made = get_user_model().objects.get_or_create(username=username)
    if not made and _holds_a_gitlab_identity(user):
        msg = f"user {username} already holds a GitLab identity under another handle"
        raise OperatorInviteError(msg)
    return user, ["created the user"] if made else []


def _hold_forge_login(user: AbstractUser, forge: str, handle: str) -> list[str]:
    """Give *user* their identity on *forge*; the registry knows every person by the GitLab one."""
    _refuse_an_identity_of_another_user(user, forge, canonical_handle(handle))
    if OperatorIdentity.objects.filter(user=user, platform=forge).exists():
        return []
    OperatorIdentity.objects.create(user=user, platform=forge, handle=handle)
    return [f"created the {_FORGE_NAMES[forge]} identity"]


def _hold_slack_identity(user: AbstractUser, slack_id: str) -> list[str]:
    _refuse_an_identity_of_another_user(user, _SLACK, slack_id)
    stale = list(OperatorIdentity.objects.filter(user=user, platform=_SLACK).exclude(handle=slack_id))
    current, made = OperatorIdentity.objects.get_or_create(user=user, platform=_SLACK, handle=slack_id)
    if not stale:
        return ["created the Slack identity"] if made else []
    _rekey([each.key for each in stale], current.key)
    OperatorIdentity.objects.filter(pk__in=[each.pk for each in stale]).delete()
    return ["replaced the Slack identity"]


def _registered_by_signing_in() -> QuerySet[AbstractUser]:
    other_identities = OperatorIdentity.objects.exclude(platform=GOOGLE_PLATFORM).values("user_id")
    return (
        users_without_site_access()
        .filter(operator__isnull=True)
        .filter(operator_identities__platform=GOOGLE_PLATFORM)
        .exclude(pk__in=other_identities)
    )


def _take_over_what_signing_in_registered(user: AbstractUser, email: str) -> None:
    named = _identity(GOOGLE_PLATFORM, email)
    if named is None or named.user.pk == user.pk or not _registered_by_signing_in().filter(pk=named.user.pk).exists():
        return
    signed_up = named.user
    named.user = user
    named.save(update_fields=["user"])
    signed_up.delete()


def _hold_google_identity(user: AbstractUser, email: str) -> list[str]:
    with transaction.atomic():
        _take_over_what_signing_in_registered(user, email)
        _refuse_an_identity_of_another_user(user, GOOGLE_PLATFORM, email)
        stale = list(OperatorIdentity.objects.filter(user=user, platform=GOOGLE_PLATFORM).exclude(handle=email))
        for row in stale:
            row.deactivate()
        replaced = bool(stale)
        _, made = OperatorIdentity.objects.get_or_create(user=user, platform=GOOGLE_PLATFORM, handle=email)
    if replaced:
        return ["replaced the Google identity"]
    return ["created the Google identity"] if made else []


def _rekey(old_keys: list[str], new_key: str) -> None:
    Ticket.objects.filter(requested_by__in=old_keys).update(requested_by=new_key)
    OnBehalfApproval.objects.filter(approver_id__in=old_keys).update(approver_id=new_key)
    OnBehalfAudit.objects.filter(approver_id__in=old_keys).update(approver_id=new_key)


def _refuse_an_identity_of_another_user(user: AbstractUser, platform: str, handle: str) -> None:
    named = _identity(platform, handle)
    if named is not None and named.user.pk != user.pk:
        msg = f"the {platform} identity {handle} already belongs to another user ({named.user.get_username()})"
        raise OperatorInviteError(msg)


def _link_row_to(row: Operator, user: AbstractUser) -> list[str]:
    if row.user_id == user.pk:
        return []
    holder = Operator.objects.filter(user=user).exclude(pk=row.pk).first()
    if holder is not None:
        msg = f"user {user.get_username()} is already linked to registry row {holder.gitlab_handle}"
        raise OperatorInviteError(msg)
    row.user = user
    row.save(update_fields=["user"])
    return ["linked the registry row to the user"]


def _make_an_operator_without_a_password(user: AbstractUser) -> list[str]:
    if user.is_superuser and user.is_active and not user.has_usable_password():
        return []
    get_user_model().objects.filter(pk=user.pk).update(is_superuser=True, is_active=True, password=make_password(None))
    user.refresh_from_db()
    return ["made the user an approved operator with no usable password"]
