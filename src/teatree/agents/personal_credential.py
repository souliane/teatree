"""The credential a person's own run rides, from their own pool and never from the instance's."""

from django.contrib.auth.models import AbstractBaseUser

from teatree.config import AgentHarnessProvider
from teatree.credential_config import CREDENTIAL_TYPE, PassPathSelector, TokenKind, resolve_owned_credential
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential, CredentialError
from teatree.utils.secrets import AccountPool

type AnthropicCredential = AnthropicSubscriptionCredential | AnthropicApiKeyCredential


PROVIDE_A_CREDENTIAL = "save your own Claude login or Anthropic API key on the dashboard's secrets page"


class UserCredentialMissingError(CredentialError):
    """The user who started the work has no credential of the kind the dispatch needs."""


def user_credential(user: AbstractBaseUser, pool: AccountPool, *, skipping: frozenset[str]) -> AnthropicCredential:
    kind = TokenKind(pool.kind)
    credential = (
        resolve_owned_credential(kind, pool.owner, CREDENTIAL_TYPE[kind], skipping=skipping) if pool.owner else None
    )
    if credential is None:
        name = user.get_username()
        message = (
            f"{name} has no {kind.value} AI credential; the instance credential is not used for user-started "
            f"work — {PROVIDE_A_CREDENTIAL}"
        )
        raise UserCredentialMissingError(message)
    return credential


def user_pool(owner: str, provider: AgentHarnessProvider | None) -> AccountPool:
    if provider is AgentHarnessProvider.API_KEY:
        return AccountPool(TokenKind.API_KEY, owner)
    if provider is AgentHarnessProvider.SUBSCRIPTION_OAUTH:
        return AccountPool(TokenKind.OAUTH, owner)
    return AccountPool(unpinned_kind(owner), owner)


def unpinned_kind(owner: str) -> TokenKind:
    """The kind a person's run rides with no single kind pinned: their own login when they keep one, else their key."""
    return TokenKind.OAUTH if owner and PassPathSelector.pool(TokenKind.OAUTH, owner=owner) else TokenKind.API_KEY
