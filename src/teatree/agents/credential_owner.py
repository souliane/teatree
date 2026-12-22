"""Which credential pool serves the requester and follows the task across attempts."""

from dataclasses import dataclass
from datetime import datetime

from django.contrib.auth.models import AbstractBaseUser

from teatree.agents.personal_credential import PROVIDE_A_CREDENTIAL
from teatree.core.models import OperatorIdentity, Task, UsageWindowState
from teatree.core.models.task_claim_identity import claim_fields
from teatree.credential_config import PassPathSelector, TokenKind, oauth_lane_available
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER, AccountPool, account_owner_enrolled


@dataclass(frozen=True, slots=True)
class CredentialOwner:
    user: AbstractBaseUser | None = None
    key: str = ""

    @property
    def refusal(self) -> str | None:
        if self.key and self.user is None:
            return "The recorded account owner no longer matches the requester. The instance credential is not used."
        return None

    def settle_on(self, task: Task) -> bool:
        """Bind the personal pool for this claim and its retries, returning false if the claim moved."""
        if not self.key or task.account_owner:
            return True
        owned = Task.objects.filter(pk=task.pk, **{**claim_fields(task), "status": task.status})
        if owned.filter(account_owner="").update(account_owner=self.key):
            task.account_owner = self.key
            return True
        current_owner = owned.values_list("account_owner", flat=True).first()
        if current_owner is None:
            return False
        task.account_owner = current_owner
        return True


def credential_owner(task: Task) -> CredentialOwner:
    """An admin uses a personal pool from enrollment, or from the run that settled it, through the last retry."""
    requester = task.ticket.requested_by
    try:
        identity = OperatorIdentity.objects.of(requester) if requester else None
    except ValueError:
        identity = None
    if identity is None:
        return CredentialOwner(key=task.account_owner)
    owner = _person(identity.user)
    if task.account_owner:
        return CredentialOwner(identity.user if task.account_owner == owner else None, task.account_owner)
    if OperatorIdentity.objects.names_an_admin(identity.platform, identity.handle) and not (
        account_owner_enrolled(owner)
        or task.attempts.filter(account_owner=owner).exists()
        or _has_own_credential(identity.user)
    ):
        return CredentialOwner()
    return CredentialOwner(identity.user, owner)


def signer_owner(task: Task, pool: AccountPool | None) -> str:
    if pool is None:
        return credential_owner(task).key
    return pool.owner if pool.personal else ""


def route_credential_owner(task: Task | None, pool: AccountPool | None = None) -> str:
    owner = signer_owner(task, pool) if task is not None else ""
    return owner or INSTANCE_ACCOUNT_OWNER


def another_pool_login_serves(task: Task, *, refused: str, pool: AccountPool | None = None) -> bool:
    """Whether a login of the pool this work rides, other than *refused* and those refused lately, can serve it now."""
    skipping = task.attempts.refused_logins() | {refused}
    return oauth_lane_available(scope=task.ticket.overlay or "", skipping=skipping, owner=signer_owner(task, pool))


def answers_to_own_pool(task: Task | None) -> bool:
    """Whether the work rides a person's own pool, which alone, never the instance's, decides whether it can run."""
    return task is not None and bool(credential_owner(task).key)


def instance_window_over(task: Task | None, lane: str, *, now: datetime) -> UsageWindowState | None:
    """The instance's uncleared window over *lane* when it binds this run; a person's run answers to their own pool."""
    if answers_to_own_pool(task):
        return None
    window = UsageWindowState.objects.active_for_lane(lane)
    return None if window is None or window.should_clear(now) else window


def user_credential_refusal(task: Task) -> str | None:
    """Why user-started work must not run, or ``None``: a user with no credential never falls to the instance's."""
    owner = credential_owner(task)
    user = owner.user
    if user is None or _has_own_credential(user):
        return owner.refusal
    name = user.get_username()
    return (
        f"{task.ticket.requested_by} ({name}) started this ticket and has no AI credential; the instance "
        f"credential is not used for user-started work — {PROVIDE_A_CREDENTIAL}"
    )


def _person(user: AbstractBaseUser) -> str:
    identity = OperatorIdentity.objects.filter(user=user).order_by("platform", "handle").first()
    return identity.key if identity is not None else ""


def _own_accounts(user: AbstractBaseUser, kind: TokenKind) -> list[str]:
    """The entries of *user*'s own accounts of *kind*, as the overlay's account source names them; none without one."""
    person = _person(user)
    return PassPathSelector.pool(kind, owner=person) if person else []


def _has_own_credential(user: AbstractBaseUser) -> bool:
    return any(_own_accounts(user, kind) for kind in TokenKind)
