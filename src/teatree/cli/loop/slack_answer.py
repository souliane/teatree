"""``t3 loop slack-answer`` subcommands — the reactive Slack-answer loop's queue view.

Split out of ``teatree.cli.loop`` so that file stays under the
module-health public-function cap: this is the reactive, token-cheap
Slack-answer loop's CLI surface (``status``), mirroring the inline
``self-improve`` subapp's shape. The assembled
:data:`slack_answer_app` is imported back by ``teatree.cli.loop`` and
registered via ``loop_app.add_typer(..., name="slack-answer")``.
"""

import typer

from teatree.utils.django_bootstrap import ensure_django

slack_answer_app = typer.Typer(
    name="slack-answer",
    help=(
        "Reactive, token-cheap Slack-answer loop. The inbound-event wake is the "
        "primary drain (~1s); the worker's timer is the fallback safety net on a 5m "
        "default cadence, on a separate LoopLease so a long answer cycle never blocks "
        "a fast regular tick."
    ),
    no_args_is_help=True,
)


@slack_answer_app.command("status")
def slack_answer_status_command() -> None:
    """Show the reactive Slack-answer loop's unreplied queue depth."""
    ensure_django()

    from teatree.core.models import PendingChatInjection
    from teatree.loop.scanners.owner_dm_rows import owner_dm_rows

    count = owner_dm_rows(PendingChatInjection.loop_unreplied()).count()
    if not count:
        typer.echo("Slack-answer queue empty — nothing loop-unreplied.")
        return
    typer.echo(f"{count} loop-unreplied Slack message(s) awaiting the next reactive cycle.")


__all__ = ["slack_answer_app"]
