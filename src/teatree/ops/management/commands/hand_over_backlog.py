"""``t3 teatree hand_over_backlog`` — the issues this box is not working, handed to another box."""

from typing import Annotated

import httpx
import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand

from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.backlog_handover import BacklogHandover
from teatree.utils.run import redact_secrets

_OUTSIDE = "not handed over, outside the factory's own repos"


class Command(TyperCommand):
    def handle(
        self,
        *,
        to: Annotated[str, typer.Option("--to", help="The box that takes the issues.")] = "",
        apply: Annotated[bool, typer.Option("--apply", help="Write the labels; without it, only list.")] = False,
    ) -> None:
        """List the open issues only this box marks and is not working; --apply hands them to --to."""
        if apply and not direct_owner_action():
            self.stderr.write("handing the backlog over runs from an admin's own terminal, not from an agent or a task")
            raise SystemExit(2)
        handover = BacklogHandover(get_overlay(FACTORY_OVERLAY).config, to)
        try:
            handover.run(apply=apply)
        except (ValueError, httpx.HTTPError) as exc:
            if handover.result:
                self._report(handover, apply=apply)
            raise CommandError(redact_secrets(str(exc))) from exc
        self._report(handover, apply=apply)
        if unreadable := handover.result.unreadable:
            msg = f"{len(unreadable)} project(s) could not be read: {', '.join(unreadable)}"
            raise CommandError(msg)

    def _report(self, handover: BacklogHandover, *, apply: bool) -> None:
        result = handover.result
        verb = "moved" if apply else "would move"
        for url in result.movable:
            self.stdout.write(f"{verb} to {handover.target}\t{url}")
        for pk, url in result.set_aside.items():
            self.stdout.write(f"{'set aside' if apply else 'would set aside'} ticket {pk}\t{url}")
        for url in result.held:
            self.stdout.write(f"stays, this box is working it\t{url}")
        for url in result.outside:
            self.stdout.write(f"{_OUTSIDE}\t{url}")
        for project, cause in result.unreadable.items():
            self.stdout.write(f"could not read {project}\t{cause}")
        self.stdout.write(f"{len(result.movable)} item(s) {verb}")
