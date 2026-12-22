"""A person's own mailbox: their connected Microsoft grant opens it, and nobody else's is ever tried."""

import logging
from collections.abc import Callable

from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.operator import OperatorRoleError
from teatree.ops.models.user_secret import UserSecretError
from teatree.outlook import outlook
from teatree.secret_store.secret_registry import MICROSOFT_USER_TOKENS
from teatree.secret_writer.client import SecretWriterError
from teatree.user_secrets.personal_access import operator_of, own_token, setup_link

logger = logging.getLogger(__name__)


def _keep(operator: Operator) -> Callable[[str], None]:
    def keep_rotated(refresh_token: str) -> None:
        try:
            UserSecret.objects.rotate(operator, "microsoft", refresh_token)
        except (SecretWriterError, UserSecretError):
            logger.warning("the rotated Microsoft refresh token of %s could not be stored", operator.gitlab_handle)

    return keep_rotated


def open_for_admin(handle: str = "") -> outlook.Mailbox:
    """The mailbox of the admin a shell on the factory acts for: the one named, else the merge pool's holder."""
    try:
        admin = Operator.objects.named_admin(handle)
    except OperatorRoleError as exc:
        raise outlook.OutlookCredentialsError(str(exc)) from exc
    return open_for(f"gitlab:{canonical_handle(admin.gitlab_handle)}")


def open_for(person: str) -> outlook.Mailbox:
    """The mailbox of *person*, a registered person's sign-in key; one with no connection is refused by name."""
    operator = operator_of(person)
    if operator is None:
        msg = (
            f"no mailbox can be read for {person or 'nobody'}: they are not an active registered person. "
            f"An admin registers them, then they connect Microsoft at {setup_link()}"
        )
        raise outlook.OutlookCredentialsError(msg)
    if not (refresh_token := own_token(operator, "microsoft", MICROSOFT_USER_TOKENS)):
        msg = (
            f"{operator.gitlab_handle} has no Microsoft connection, so no mailbox is read. "
            f"Connect Microsoft at {setup_link()}, then ask again"
        )
        raise outlook.OutlookCredentialsError(msg)
    return outlook.open_mailbox(outlook.PersonalConnection(refresh_token, _keep(operator)))
