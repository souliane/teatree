"""The factory's commit identity at boot: the stored setting, else filled once from the factory's forge account.

The account is the one the factory's code host signs in as: the bot's on a company instance, the person's own on a
personal one. It is the author and committer of the factory's own commits; on a company instance it is never the merge
pool account that approves and merges.
"""

import re

from django.db import transaction

from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.models import ConfigSetting
from teatree.core.push.factory_commit_identity import SETTING_KEY, CommitIdentity, FactoryCommitIdentityError
from teatree.deployment_mode import CommitAccount, commit_account
from teatree.forge_identity.introspect import UNREADABLE_ERRORS
from teatree.forge_identity.users import ConfiguredOperators
from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.run import CommandFailedError
from teatree.utils.secrets import SecretStoreError

#: A forge's private commit address carries the user id before the login: ``<id>-`` on GitLab, ``<id>+`` on GitHub.
_USER_ID_PREFIX = re.compile(r"^\d+[-+]")


#: How an admin names the merge account a company instance keeps apart from the factory's commits.
NAME_THE_MERGE_ACCOUNT = "t3 teatree operator_role <admin-handle> admin --by <admin-handle> --merge-pool"


class MergeAccountIdentityError(RuntimeError):
    @classmethod
    def committing_as(cls, handle: str) -> "MergeAccountIdentityError":
        return cls(
            f"the commit identity is the merge pool account {handle}, which approves and merges; the factory's commits "
            f"are the bot's, so set {SETTING_KEY} to the factory bot's name and address"
        )

    @classmethod
    def unnamed(cls) -> "MergeAccountIdentityError":
        return cls(
            "a company instance needs its merge account, the admin who holds the merge pool, and no admin holds the "
            f"merge pool, so nothing can merge; name it with `{NAME_THE_MERGE_ACCOUNT}`"
        )


class NoCommitIdentityError(RuntimeError):
    def __init__(self, cause: str) -> None:
        super().__init__(f"the {SETTING_KEY} setting is empty and the factory's forge account gave none: {cause}")


def settle_commit_identity() -> str:
    """The line saying what was filled, ``""`` when the stored identity stands; raises when neither source gives one."""
    merge_account = _merge_account()
    stored = str(ConfigSetting.objects.get_effective(SETTING_KEY) or "").strip()
    if stored:
        _refuse_the_merge_account(CommitIdentity.parse(stored), merge_account)
        return ""
    identity = _forge_account_identity(merge_account)
    with transaction.atomic():
        # Filled once: a value stored while the account was being asked stays.
        if str(ConfigSetting.objects.get_effective(SETTING_KEY) or "").strip():
            return ""
        ConfigSetting.objects.set_value(SETTING_KEY, str(identity))
    return f"{SETTING_KEY} filled from the factory's forge account: {identity}"


def _forge_account_identity(merge_account: str) -> CommitIdentity:
    try:
        if (host := code_host_from_overlay(FACTORY_OVERLAY)) is None:
            msg = "no forge token is stored"
            raise NoCommitIdentityError(msg)
        account = host.signed_in_account()
        if not (account.name and account.commit_address):
            msg = "the account shows no name and commit address"
            raise NoCommitIdentityError(msg)
        identity = CommitIdentity.parse(f"{account.name} <{account.commit_address}>")
    except (*UNREADABLE_ERRORS, CommandFailedError, SecretStoreError, FactoryCommitIdentityError) as unreadable:
        msg = f"it could not be read ({type(unreadable).__name__})"
        raise NoCommitIdentityError(msg) from unreadable
    _refuse_the_merge_account(identity, merge_account, account.login)
    return identity


def _merge_account() -> str:
    """The merge pool holder a company instance keeps apart from its commits; ``""`` on a personal one."""
    # A personal instance commits as its person, who is also the one who approves and merges.
    if commit_account() is CommitAccount.PERSON:
        return ""
    if not (handle := ConfiguredOperators.resolve()):
        raise MergeAccountIdentityError.unnamed()
    return handle


def _refuse_the_merge_account(identity: CommitIdentity, handle: str, login: str = "") -> None:
    if not handle:
        return
    emails = Operator.objects.filter(holds_merge_pool=True).values_list("user__email", flat=True)
    local = _USER_ID_PREFIX.sub("", identity.email.partition("@")[0])
    names = {canonical_handle(name) for name in (login, local, identity.name)}
    if handle in names or identity.email.casefold() in {str(email).casefold() for email in emails if email}:
        raise MergeAccountIdentityError.committing_as(handle)
