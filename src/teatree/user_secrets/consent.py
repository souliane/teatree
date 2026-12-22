"""A person's GitLab approval consent, kept as their own secret: written at consent and each refresh, never pasted."""

from django.views.decorators.debug import sensitive_variables

from teatree.core.models.operator_grant import OperatorGrant
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import UserSecretError
from teatree.secret_store import secret_registry, user_secret_ids
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.secret_writer.client import SecretWriterClient, SecretWriterError

_BY = "the approval consent"
_REMOVED = "the consent was removed; only a new consent stores one again"


def holder(name: str) -> Operator | None:
    """The active operator whose consent entry *name* is; ``None`` for any other name."""
    if secret_registry.find(name) is not secret_registry.GITLAB_APPROVAL_CONSENT:
        return None
    person = secret_registry.GITLAB_APPROVAL_CONSENT.person(name)
    handle = person[1] if person is not None else ""
    return Operator.objects.filter(active=True, gitlab_handle__iexact=handle).first() if handle else None


def _active(operator: Operator) -> bool:
    return operator.user_secrets.filter(kind=user_secret_ids.CONSENT_KIND, state=UserSecret.State.ACTIVE).exists()


def writable(name: str) -> bool:
    """Whether a refresh of the consent *name* names could be stored now: only an ACTIVE consent is refreshed."""
    operator = holder(name)
    return operator is not None and _active(operator) and SecretWriterClient().healthy()


def _write(operator: Operator, value: str) -> UserSecret | None:
    """A new consent activates its row; a refresh rotates the ACTIVE one and stores nothing for a removed consent."""
    if _active(operator):
        return UserSecret.objects.rotate(operator, user_secret_ids.CONSENT_KIND, value)
    if OperatorGrant.objects.filter(user_id=operator.user_id, forge="gitlab").exists():
        return None
    return UserSecret.objects.plug(operator, user_secret_ids.CONSENT_KIND, "", value, by=_BY)


@sensitive_variables("value")
def store(name: str, value: str) -> None:
    """Store *value* as the consent *name* names; a refusal names why, never the value."""
    operator = holder(name)
    if operator is None:
        raise FactoryStoreError.write_refused(name, secret_registry.cluster_id(name))
    try:
        written = _write(operator, value)
    except (UserSecretError, SecretWriterError, user_secret_ids.UserSecretIdError) as exc:
        message = f"the approval consent {name!r} was not stored: {exc}"
        raise FactoryStoreError(message) from None
    if written is None:
        message = f"the approval consent {name!r} was not stored: {_REMOVED}"
        raise FactoryStoreError(message)


def forget(name: str) -> bool:
    operator = holder(name)
    if operator is None:
        raise FactoryStoreError.write_refused(name, secret_registry.cluster_id(name))
    row = operator.user_secrets.filter(kind=secret_registry.CONSENT_KIND, state=UserSecret.State.ACTIVE).first()
    if row is None:
        return False
    row.remove()
    return True
