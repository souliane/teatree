"""``t3 teatree backfill_instance_labels`` — the unmarked owner's label on the bot's open unlabelled items."""

from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand

from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.instance_label_backfill import InstanceLabelBackfill


class Command(TyperCommand):
    def handle(
        self,
        *,
        apply: Annotated[bool, typer.Option("--apply", help="Write the labels; without it, only list.")] = False,
    ) -> None:
        """List the bot's open merge requests and issues with no box label; --apply labels them."""
        backfill = InstanceLabelBackfill(get_overlay(FACTORY_OVERLAY).config)
        try:
            found = backfill.run(apply=apply)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        verb = "labelled" if apply else "would label"
        for item in found:
            self.stdout.write(f"{verb} {backfill.label}\t{item.kind}\t{item.url}")
        self.stdout.write(f"{len(found)} item(s) {verb}")
