"""``t3 loop drain-queue`` subcommands — the reactive DB-queue drain's queue view.

Split out of ``teatree.cli.loop`` so that file stays under the module-health
public-function cap: this is the reactive, mechanical DB-queue drain loop's CLI
surface (``status``), mirroring the ``slack-answer`` /
``self-improve`` subapps' shape. The assembled :data:`drain_queue_app` is imported
back by ``teatree.cli.loop`` and registered via
``loop_app.add_typer(..., name="drain-queue")``.
"""

import typer

from teatree.utils.django_bootstrap import ensure_django

drain_queue_app = typer.Typer(
    name="drain-queue",
    help=(
        "Reactive DB-queue drain loop — keeps the django-tasks DB queue advancing "
        "without an always-on `db_worker`. Runs on a tight cadence (default 30s) on "
        "the `loop-drain-queue` LoopLease: it retires stale READY jobs, then drains a "
        "bounded batch of the fresh remainder, and stands down while a live worker "
        "holds either worker singleton."
    ),
    no_args_is_help=True,
)


@drain_queue_app.command("status")
def drain_queue_status_command() -> None:
    """Show how many READY jobs are waiting in the DB queue."""
    ensure_django()

    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    count = DBTaskResult.objects.filter(status=TaskResultStatus.READY).count()
    if not count:
        typer.echo("DB queue empty — no READY jobs awaiting the next drain cycle.")
        return
    typer.echo(f"{count} READY job(s) awaiting the next reactive drain cycle.")


__all__ = ["drain_queue_app"]
