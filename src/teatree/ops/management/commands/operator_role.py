"""``manage.py operator_role <handle> <role> --by <admin>`` — an admin gives or takes back the admin role."""

from socket import gethostname
from typing import Annotated

import typer
from django.core.management import CommandError
from django.db import transaction
from django_typer.management import TyperCommand

from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError


class Command(TyperCommand):
    def handle(
        self,
        handle: Annotated[str, typer.Argument(help="The GitLab handle on the operator registry row.")],
        role: Annotated[str, typer.Argument(help="admin or collaborator; several people can be admin.")],
        by: Annotated[str, typer.Option("--by", help="The GitLab handle of the active admin who makes the change.")],
        *,
        merge_pool: Annotated[
            bool, typer.Option("--merge-pool", help="Also make this admin the one whose own token pool merges.")
        ] = False,
    ) -> None:
        """Change a registry person's role from an admin's own terminal; the row records who, when and from where."""
        if not direct_owner_action():
            msg = "a role change runs from an admin's own terminal, not from an agent or a task"
            raise CommandError(msg)
        try:
            with transaction.atomic():
                outcome = Operator.objects.set_role(handle, role, by=by, where=f"terminal on {gethostname()}")
                if merge_pool:
                    outcome = f"{outcome}; {Operator.objects.hand_merge_pool(handle, by=by)}"
        except OperatorRoleError as refused:
            raise CommandError(str(refused)) from refused
        self.stdout.write(outcome)
