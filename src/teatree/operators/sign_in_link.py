"""The one-use link that signs an invited person in, for an instance nobody can sign in to yet."""

from teatree.core.operator_auth.operator_login import create_local_login_link
from teatree.operators.operator_link import OperatorInviteError, invitable_row
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError


def sign_in_path(handle: str = "") -> str:
    """The path of a one-use link that signs an invited person in, for two minutes; without *handle*, the only admin."""
    try:
        row = invitable_row(handle) if handle.strip() else Operator.objects.named_admin()
    except OperatorRoleError as refused:
        raise OperatorInviteError(str(refused)) from refused
    if row.user is None:
        msg = f"{row.gitlab_handle} is not linked to a sign-in: run `operators invite {row.gitlab_handle}` first"
        raise OperatorInviteError(msg)
    return create_local_login_link(row.user)
