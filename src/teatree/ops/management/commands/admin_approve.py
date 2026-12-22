from typing import Annotated

import typer
from django_typer.management import TyperCommand

from teatree.approvals.admin_approval import AdminApproval


class Command(TyperCommand):
    help = (
        "Approve a factory merge request in an admin's name, for one exact commit, from a hand session. Every refusal "
        "comes before the first write; the forge receives the sha, so a head that moves is refused there as well."
    )

    def handle(
        self,
        url: Annotated[str, typer.Argument(help="The merge request's URL.")],
        *,
        sha: Annotated[str, typer.Option(help="The full 40-hex commit sha the live head must be.")] = "",
        admin: Annotated[str, typer.Option(help="The admin it acts for; needed when several are active.")] = "",
    ) -> None:
        message, code = AdminApproval(url, sha, admin).run()
        if code:
            self.stderr.write(message)
            raise SystemExit(code)
        self.stdout.write(message)
