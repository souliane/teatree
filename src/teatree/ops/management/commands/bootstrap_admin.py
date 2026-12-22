"""``t3 teatree bootstrap_admin`` — a person registers the first admin of a fresh instance; safe to repeat."""

import os
from typing import Annotated

import typer
from django.core.management import CommandError
from django_typer.management import TyperCommand

from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.operators.first_admin import FirstAdminRefusedError, bootstrap_admin, requested


class Command(TyperCommand):
    help = "Register the first admin of a fresh instance; refused once a different admin exists."

    def handle(
        self,
        handle: Annotated[
            str, typer.Argument(help="The admin's forge handle; defaults to FACTORY_BOOTSTRAP_ADMIN.")
        ] = "",
        slack_id: Annotated[
            str, typer.Option(help="The admin's Slack member id; defaults to FACTORY_BOOTSTRAP_ADMIN_SLACK_ID.")
        ] = "",
    ) -> None:
        if not direct_owner_action():
            msg = "the first admin is registered from a person's own terminal, not from an agent or a task"
            raise CommandError(msg)
        named_handle, named_slack_id = requested(os.environ)
        try:
            outcome = bootstrap_admin(handle or named_handle, slack_id=slack_id or named_slack_id)
        except FirstAdminRefusedError as refused:
            raise CommandError(str(refused)) from refused
        self.stdout.write(outcome)
