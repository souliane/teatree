"""``t3 teatree operators`` — the people the factory admits: invite, and the smoke of one person's path."""

from typing import Annotated

import typer
from django.core.management import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.operators import onboarding_smoke
from teatree.operators.operator_link import OperatorInviteError, invite
from teatree.operators.sign_in_link import sign_in_path


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Link a registry row to the person who signs in: invite <handle>."""

    @command(name="invite")
    def invite_command(
        self,
        handle: Annotated[str, typer.Argument(help="The forge handle on the operator registry row.")],
        google_email: Annotated[
            str, typer.Option(help="The email the person signs in with to the MCP over HTTPS.")
        ] = "",
    ) -> None:
        """Create or update the user and its forge and Slack identities from the registry row; safe to repeat."""
        try:
            invitation = invite(handle, google_email=google_email)
        except OperatorInviteError as refused:
            raise CommandError(str(refused)) from refused
        self.stdout.write(invitation.summary)

    @command(name="sign-in-link")
    def sign_in_link_command(
        self,
        handle: Annotated[
            str, typer.Argument(help="The forge handle on the operator registry row; defaults to the only admin.")
        ] = "",
    ) -> None:
        """Print the path of a one-use sign-in link, good for two minutes: append it to the dashboard's address."""
        if not direct_owner_action():
            msg = "a sign-in link is made from a person's own terminal, not from an agent or a task"
            raise CommandError(msg)
        try:
            self.stdout.write(sign_in_path(handle))
        except OperatorInviteError as refused:
            raise CommandError(str(refused)) from refused

    @command(name="smoke")
    def smoke_command(
        self, handle: Annotated[str, typer.Argument(help="The GitLab handle on the operator registry row.")]
    ) -> None:
        """Check one person's whole path, one line per check, and stop with a failing exit at the first that fails."""
        for check in onboarding_smoke.run(handle):
            self.stdout.write(check.line())
            if not check.ok:
                raise SystemExit(1)
