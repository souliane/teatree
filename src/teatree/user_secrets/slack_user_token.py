"""The Slack user tokens: the admin the overlay serves, and a person's own for the links they hand over."""

from teatree.llm.credentials import Credential
from teatree.operators.operator_handle import canonical_handle
from teatree.seam_default.credentials import factory_config
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import SLACK_USER_TOKENS

_NO_SLACK_OWNER = "no active admin has the Slack id %r: no Slack user token is read, so the bot acts alone"


def owner_slack_id() -> str:
    """The overlay registry row's Slack id."""
    return factory_config().slack_user_id


def owner_slack_entry(slack_user_id: str) -> str:
    from teatree.ops.models import Operator

    owner = Operator.objects.admin_with_slack_id(slack_user_id)
    return SLACK_USER_TOKENS.instance(canonical_handle(owner.gitlab_handle)) if owner else ""


def owner_slack_user_token(slack_user_id: str) -> str:
    if entry := owner_slack_entry(slack_user_id):
        return Credential.recorded(pass_store.pass_or_default(entry))
    pass_store.report_once(_NO_SLACK_OWNER, slack_user_id)
    return ""


def personal_slack_token(handle: str) -> str:
    """The token one person connected for themselves, by their forge handle; no other person's is ever returned."""
    return pass_store.pass_or_default(SLACK_USER_TOKENS.instance(canonical_handle(handle)))
