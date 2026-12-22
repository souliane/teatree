"""``t3 teatree mutant_table`` — measure | show | justify | check: which added tests kill a unique mutant."""

import os
from pathlib import Path
from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.core.invocation_cwd import operator_cwd
from teatree.core.quality_job_route import QualityJobRoute
from teatree.mutant_table.change import ChangeSet
from teatree.mutant_table.engine import MutantRun
from teatree.mutant_table.push_advisory import MEASURE, advisory, is_factory_repo
from teatree.mutant_table.receipt import Justifications, MutantTable
from teatree.mutant_table.verdict import listings
from teatree.utils.git_containment.checkout_content import QualityTool

_REPO_HELP = "Repository to read (default: where t3 was invoked)."
_NO_TABLE = f"no mutant table for this head; run `{MEASURE} <head>`"
_ZERO_SHA = "0" * 40


def _repo(repo: Path | None) -> Path:
    return operator_cwd() / (repo or Path())


def _factory_repo(repo: Path | None) -> Path:
    root = _repo(repo)
    if not is_factory_repo(root):
        msg = f"the mutant table covers the factory's own repositories only, and {root} is not one"
        raise CommandError(msg)
    return root


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Which tests a change adds that kill a source mutant no other test kills.

        `measure` runs mutmut once over the changed source, in a
        scratch checkout, and keeps the kill table for the head. `show` prints it with a verdict per
        added test. `justify` records what a listed test pins that the table cannot express.
        `check` warns on stderr and exits zero; mutation findings are advisory. The critic never reads this table.
        """

    @command()
    def measure(
        self,
        *,
        expect_sha: Annotated[str, typer.Option(help="The head you committed; refused if HEAD moved.")],
        repo: Annotated[Path | None, typer.Option(help=_REPO_HELP)] = None,
    ) -> None:
        """Measure the head's added tests and keep the table."""
        root = _factory_repo(repo)
        if (routed := QualityJobRoute.run(QualityTool.MUTANT_TABLE, root, expect_sha=expect_sha)) is not None:
            if routed.status:
                raise CommandError(routed.report)
            self.stdout.write(routed.report)
            return
        change = ChangeSet.read(root)
        if not change.head.startswith(expect_sha):
            msg = f"HEAD is {change.head[:8]}, not {expect_sha[:8]}: commit first, then measure the head you tested"
            raise CommandError(msg)
        table = MutantRun(change).measure()
        table.write(root)
        self.stdout.write(f"measured {len(table.rows)} test(s) at {change.head[:8]}; run `show` for the verdicts")

    @command()
    def show(self, *, repo: Annotated[Path | None, typer.Option(help=_REPO_HELP)] = None) -> None:
        """Print each mutant with its killing tests, then a verdict per added test."""
        root = _factory_repo(repo)
        change = ChangeSet.read(root)
        table = MutantTable.read(root)
        if table is None or table.head != change.head:
            raise CommandError(_NO_TABLE)
        mutants = sorted({mutant for row in table.rows for mutant in (*row.killed, *row.survived)})
        self.stdout.write("## Mutants and the tests that kill them")
        for mutant in mutants:
            killers = [row.node for row in table.rows if mutant in row.killed]
            self.stdout.write(f"- {mutant}: {', '.join(killers) or 'SURVIVED'}")
        justified = Justifications.read(root).valid_for(change.added)
        listed = {entry.node: entry for entry in listings(table.rows, sorted(change.added), justified=justified)}
        self.stdout.write("## Verdict per added test")
        for node in sorted(change.added):
            verdict = f"LISTED {listed[node].render()}" if node in listed else "kept"
            self.stdout.write(f"- {node}: {verdict}")

    @command()
    def justify(
        self,
        node: Annotated[str, typer.Argument(help="An added test's node id, as `show` prints it.")],
        *,
        why: Annotated[str, typer.Option(help="What the test pins that no source mutant can express.")],
        repo: Annotated[Path | None, typer.Option(help=_REPO_HELP)] = None,
    ) -> None:
        """Keep a listed test; editing the test voids this."""
        root = _factory_repo(repo)
        change = ChangeSet.read(root)
        if node not in change.added:
            msg = f"{node} is not a test this change adds or edits"
            raise CommandError(msg)
        Justifications.read(root).with_entry(node, change.added[node], why).write(root)
        self.stdout.write(f"justified {node}")

    # Named `check` on the CLI only: a METHOD named `check` replaces Django's system-check entry point.
    @command(name="check")
    def check_push_readiness(self, *, repo: Annotated[Path | None, typer.Option(help=_REPO_HELP)] = None) -> None:
        """Report mutation findings on stderr without blocking a push, as `t3 push` does before it pushes."""
        head = os.environ.get("PRE_COMMIT_TO_REF", "")
        remote = os.environ.get("PRE_COMMIT_REMOTE_NAME") or "origin"
        detail = "" if head == _ZERO_SHA else advisory(_repo(repo), head, remote)
        if detail:
            self.stderr.write(detail)
        else:
            self.stdout.write("mutant table: no added test is listed")
