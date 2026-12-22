"""Whose own connection a read uses: the registered person the caller is, and the page that connects it."""

import os

from teatree.core.models import OperatorIdentity
from teatree.core.models.operator_identity import identity_key
from teatree.core.operator_auth.dashboard_link import SIGN_IN_FORGE, dashboard_link
from teatree.deployment_mode import holds
from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.operator import OperatorRoleError
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import SecretLabel

#: ``admin`` here, in ``personal``, lets a stdio MCP caller be the instance's one admin; no mode implies it.
STDIO_PERSON_SETTING = "FACTORY_STDIO_PERSON"
_STDIO_PERSON_ADMIN = "admin"


def setup_link() -> str:
    return dashboard_link("user-secrets")


def operator_of(person: str) -> Operator | None:
    """The active registered operator *person* (any of their sign-in keys) is; nobody else, never a guess."""
    forge_key = OperatorIdentity.objects.active().person_key(person) if person else ""
    handle = forge_key.partition(":")[2]
    return Operator.objects.filter(active=True, gitlab_handle__iexact=handle).first() if handle else None


def stdio_person_key() -> str:
    """The owner's key where a stdio MCP caller of this process may be them: ``personal`` with the setting on."""
    if holds("one_admin_caller", when_absent=True):
        return ""
    if os.environ.get(STDIO_PERSON_SETTING, "").strip() != _STDIO_PERSON_ADMIN:
        return ""
    return owner_key()


def owner_key() -> str:
    """The key of the one admin the registry names; empty when it names none."""
    try:
        admin = Operator.objects.named_admin()
    except OperatorRoleError:
        return ""
    return identity_key(SIGN_IN_FORGE, admin.gitlab_handle)


def connected(operator: Operator, kind: str) -> bool:
    return operator.user_secrets.filter(kind=kind, state=UserSecret.State.ACTIVE).exists()


def own_token(operator: Operator, kind: str, label: SecretLabel) -> str:
    """The token the operator connected for themselves; empty for one who never did or who removed it."""
    if not connected(operator, kind):
        return ""
    return pass_store.pass_or_default(label.instance(canonical_handle(operator.gitlab_handle)))
