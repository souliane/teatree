"""``t3 teatree pr-chain`` — multi-MR chain helpers around teatree-core ``pr``.

The ``ensure-worktree`` sub-command unblocks the case: a terminal
Ticket row (a prior MR shipped) plus a fresh on-disk worktree for the
next MR in the chain. Teatree-core ``pr create`` rejects with
``ticket has no worktree`` because the prior ``Worktree`` row was removed
post-merge and the new on-disk worktree was never linked. This command
attaches it so ``pr create`` finds the right branch via
``resolve_ship_worktree``. The command name is
``pr-chain`` (not ``pr``) so it lives alongside the core ``pr`` command
instead of shadowing it.
"""

import json as json_lib
import shutil
import subprocess  # noqa: S404 — a linked worktree's branch is only readable by asking git itself
from pathlib import Path
from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.core.models import Ticket
from teatree.started_tickets.pr_chain import WorktreeAdopter
from teatree.utils.env import environ

_GIT = shutil.which("git") or "git"


def _detect_branch(worktree_path: Path) -> str:
    """Return the checked-out branch of *worktree_path*, or "" if none.

    Uses ``git symbolic-ref`` so it works for a **linked** worktree (the only
    kind this command adopts): ``git worktree add`` writes ``.git`` as a *file*
    (``gitdir: …/worktrees/<name>``), not a directory, so the HEAD ref lives
    under the main clone's ``.git/worktrees/<name>/HEAD`` — unreachable by
    reading ``<worktree>/.git/HEAD`` directly. A detached HEAD has no branch,
    so ``symbolic-ref`` exits non-zero and we return "" (caller demands
    ``--branch`` explicitly).

    ``GIT_DIR`` / ``GIT_WORK_TREE`` / ``GIT_INDEX_FILE`` are scrubbed from the
    subprocess env: when set (e.g. running from inside a git hook), they
    override ``-C <path>`` and would report the *invoking* repo's branch
    instead of the target worktree's.
    """
    env = {k: v for k, v in environ().items() if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}}
    try:
        result = subprocess.run(  # noqa: S603 — no shell, and every argv element is a literal or a local path
            [_GIT, "-C", str(worktree_path), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Group root — forces sub-commands to be addressed by name."""

    @command(name="ensure-worktree")
    def ensure_worktree(
        self,
        ticket_id: Annotated[str, typer.Argument(help="Ticket pk, issue URL, or bare issue number.")],
        repo: Annotated[str, typer.Option("--repo", help="Repo identifier (e.g. 'example-api').")] = "",
        worktree_path: Annotated[
            str, typer.Option("--worktree-path", help="Filesystem path to the on-disk git worktree.")
        ] = "",
        branch: Annotated[
            str, typer.Option("--branch", help="Branch name (auto-detects from worktree HEAD if empty).")
        ] = "",
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of plain text.")] = False,
    ) -> None:
        """Attach an orphan on-disk worktree to a terminal Ticket row.

        Run this before ``t3 teatree pr create <ticket-id>`` when the ticket
        has already shipped a prior MR and a new branch+worktree exists
        for the next MR in the chain.
        """
        if not repo:
            msg = "--repo is required"
            raise CommandError(msg)
        if not worktree_path:
            msg = "--worktree-path is required"
            raise CommandError(msg)
        try:
            ticket = Ticket.objects.resolve(ticket_id)
        except Ticket.DoesNotExist as exc:
            msg = f"no ticket matching {ticket_id!r}"
            raise CommandError(msg) from exc

        wt_path = Path(worktree_path).expanduser().resolve()
        effective_branch = branch or _detect_branch(wt_path)
        if not effective_branch:
            msg = f"could not detect branch from {wt_path} — pass --branch explicitly"
            raise CommandError(msg)

        result = WorktreeAdopter(ticket, effective_branch, repo, wt_path).adopt()

        payload = {
            "adopted": result.adopted,
            "reason": result.reason,
            "worktree_id": result.worktree_id,
            "ticket_id": ticket.pk,
            "branch": effective_branch,
        }
        if json_output:
            self.stdout.write(json_lib.dumps(payload))
        else:
            self.stdout.write(result.reason)
        raise SystemExit(0 if result.adopted or result.worktree_id is not None else 1)
