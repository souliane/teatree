"""Every keystone merge is the owner's: sent by the forge writer, or by a personal instance under their own login."""

from collections.abc import Generator
from contextlib import contextmanager

from teatree.approvals.operator_identity import WriterMerge
from teatree.core.merge.bound_token import bound_merge_delegate, delegated_merge_account
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.host_kind import forge_for_repo_slug
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_identity.users import ConfiguredOperators
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.personal_actions import merges_as_the_owner
from teatree.utils.forge import FORGE_HOSTS


@contextmanager
def owner_merge_scope(slug: str) -> Generator[None]:
    if delegated_merge_account(slug) or merges_as_the_owner():
        yield
        return
    owner = ConfiguredOperators.resolve()
    relay = ForgeWriterRelay.for_venue()
    forge = forge_for_repo_slug(slug) or "gitlab"
    bots = {login.casefold() for login in declared_identities_for_url(f"https://{FORGE_HOSTS[forge]}/{slug}")}
    if not owner:
        reason = "no admin in the operator registry holds the merge pool"
    elif owner.casefold() in bots:
        reason = f"the owner account {owner} is a factory bot login"
    elif relay is None:
        reason = "the forge writer socket is not configured"
    else:
        with bound_merge_delegate(slug, WriterMerge(relay, owner, forge), owner):
            yield
        return
    msg = f"a merge is sent only by the forge writer as the owner, and {reason}; nothing was merged"
    raise MergePreconditionError(msg)
