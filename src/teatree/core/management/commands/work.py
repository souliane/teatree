"""``t3 <overlay> work status`` — is this work lost, landed, or still relevant, and may it be removed?

The one read-only verb every sweep, teardown, reclaim step, agent and person asks before
removing a branch, a checkout or a slot. It prints a table (stderr) or JSON rows (stdout)
from :mod:`teatree.core.work_disposition` and never deletes, prunes, fetches or pushes.
"""

from enum import StrEnum
from typing import IO, Annotated, cast

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.agents.work_disposition_investigation import Investigator
from teatree.core.machine_output import emit
from teatree.core.work_disposition.render import json_rows, table
from teatree.core.work_disposition.surface import Witnesses, assess_branches, assess_checkout, local_branches
from teatree.core.work_disposition.verdict import WorkDisposition


class Witness(StrEnum):
    FORGE = "forge"
    DB = "db"
    AI = "ai"
    NONE = "none"


_DEFAULT_WITNESSES = [Witness.FORGE, Witness.DB]


class Command(TyperCommand):
    help: str = "Is this work lost, landed, or still relevant, and may it be removed? (read-only)"

    @initialize()
    def init(self) -> None:
        """``t3 <overlay> work`` group root."""

    @command()
    def status(
        self,
        *,
        branch: Annotated[list[str] | None, typer.Option("--branch", help="Branch to judge; repeatable.")] = None,
        all_branches: Annotated[bool, typer.Option("--all", help="Judge every local branch.")] = False,
        path: Annotated[str, typer.Option("--path", help="Repository or checkout; alone, judge what it holds.")] = ".",
        ask: Annotated[
            list[Witness] | None,
            typer.Option(
                "--ask",
                help="Witnesses besides git, repeatable: forge, db (default both), ai (investigate the ambiguous "
                "ones), none (git only: nothing is ever safe to remove).",
            ),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON rows on stdout.")] = False,
    ) -> None:
        """Judge branches or a checkout: verdict, safe_to_remove, proof and the evidence behind it."""
        asked = set(ask or _DEFAULT_WITNESSES)
        witnesses = Witnesses(forge=Witness.FORGE in asked, task_store=Witness.DB in asked)
        if branch or all_branches:
            names = local_branches(path) if all_branches else list(branch or [])
            dispositions = assess_branches(path, names, witnesses=witnesses)
        else:
            dispositions = [assess_checkout(path, witnesses=witnesses)]
        if Witness.AI in asked:
            dispositions = _investigated(dispositions)
        self.print_result = False
        emit(
            json_rows(dispositions),
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=table(dispositions),
        )


def _investigated(dispositions: list[WorkDisposition]) -> list[WorkDisposition]:
    investigator = Investigator()
    return [investigator.investigate(item) for item in dispositions]
