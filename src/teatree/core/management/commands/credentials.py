"""Check that the instance carries an AI credential the worker can read."""

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.credential_inventory import InstanceCredential, instance_ai_credentials


class Command(TyperCommand):
    """Inspect the instance-scope AI credentials."""

    @initialize()
    def init(self) -> None:
        pass

    @command()
    def check(self) -> None:
        """List each instance AI credential with its state; exit 1 when none is usable."""
        credentials = instance_ai_credentials(fresh=True)
        for credential in credentials:
            detail = f" ({credential.detail})" if credential.detail else ""
            typer.echo(f"{credential.kind} {credential.source} {credential.entry} {credential.state}{detail}")
        if not any(credential.usable for credential in credentials):
            typer.echo(f"no instance-scope AI credential is usable: {InstanceCredential.remedy()}", err=True)
            raise SystemExit(1)
