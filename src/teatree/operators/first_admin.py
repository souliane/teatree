"""The first admin of a fresh instance: one admin row holding the merge pool, made only while no admin exists."""

from collections.abc import Mapping

from django.db import transaction

from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator

HANDLE_VARIABLE = "FACTORY_BOOTSTRAP_ADMIN"
SLACK_ID_VARIABLE = "FACTORY_BOOTSTRAP_ADMIN_SLACK_ID"


class FirstAdminRefusedError(ValueError):
    pass


def requested(environ: Mapping[str, str]) -> tuple[str, str]:
    """The handle and Slack id the environment names; an empty handle asks for nothing."""
    return environ.get(HANDLE_VARIABLE, "").strip(), environ.get(SLACK_ID_VARIABLE, "").strip()


def bootstrap_admin(handle: str, *, slack_id: str = "") -> str:
    """Register *handle* as the first admin and say what was done; refuse once a different admin exists."""
    handle = handle.strip()
    if not handle:
        msg = f"name the first admin's forge handle, as the argument or in {HANDLE_VARIABLE}"
        raise FirstAdminRefusedError(msg)
    with transaction.atomic():
        admins = list(Operator.objects.admins(include_inactive=True).select_for_update())
        if not admins:
            row = Operator.objects.filter(gitlab_handle__iexact=canonical_handle(handle)).first()
            if row is not None:
                msg = (
                    f"{row.gitlab_handle} already has a registry row with the {row.role} role and no admin exists; "
                    "change its role on the admin site, which `t3 admin` opens with a single-use link"
                )
                raise FirstAdminRefusedError(msg)
            Operator.objects.create_first_admin(handle, slack_id=slack_id.strip())
            return f"registered {handle} as the first admin; next: operators invite {handle}"
        same = _the_same_active_admin(handle, admins)
    return (
        Operator.objects.give_merge_pool_to_only_admin() or f"{same.gitlab_handle} is already an admin; nothing changed"
    )


def _the_same_active_admin(handle: str, admins: list[Operator]) -> Operator:
    same = [row for row in admins if canonical_handle(row.gitlab_handle) == canonical_handle(handle)]
    if same and same[0].active:
        return same[0]
    names = ", ".join(sorted(row.gitlab_handle for row in admins))
    msg = f"the instance already has an admin ({names}): the first-admin command makes only the first one"
    raise FirstAdminRefusedError(msg)
