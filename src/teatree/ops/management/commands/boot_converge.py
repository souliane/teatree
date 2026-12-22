"""``python -m teatree boot_converge`` — the init role's control-database steps, in one process.

The entrypoint used to start `t3` once per step, and a `t3` start costs 8-20 s on the box.
"""

import os
from typing import IO, Annotated, cast

import typer
from django_typer.management import TyperCommand

from teatree.boot.boot_converge import EXIT_CODE_BY_BOOT_STAGE, BootConverge, ConvergeError, ConvergeSettings, Stage
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store.secret_registry import DEPLOYED_SLACK_REF


class Command(TyperCommand):
    help = "Run the named init stages (prepare, secrets, agent-home, model-lane, settle, slack, verify) in one process."

    def handle(
        self,
        stages: Annotated[list[Stage], typer.Argument(help="The stages to run, in the order given.")],
        *,
        overlay_name: Annotated[str, typer.Option(help="The overlay whose Slack wiring is managed.")] = FACTORY_OVERLAY,
        slack_token_ref: Annotated[
            str, typer.Option(help="The secret-store prefix of the factory Slack bot.")
        ] = DEPLOYED_SLACK_REF,
        release: Annotated[str, typer.Option(help="The generation of the release init runs for.")] = "",
    ) -> None:
        settings = ConvergeSettings.from_environment(
            os.environ, overlay_name=overlay_name, slack_token_ref=slack_token_ref, release=release
        )
        converge = BootConverge(settings, out=cast("IO[str]", self.stdout), err=cast("IO[str]", self.stderr))
        try:
            converge.run(stages)
        except ConvergeError as refusal:
            raise SystemExit(EXIT_CODE_BY_BOOT_STAGE[refusal.stage]) from refusal
