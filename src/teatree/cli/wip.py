"""``t3 <overlay> wip`` — show the work scheduling posture and the measured admission status.

Measured admission owns task counts in every posture.
"""

import typer


def register_wip_commands(overlay_app: typer.Typer) -> None:
    """Attach the ``wip`` subgroup (``show``) to an overlay app."""
    wip_group = typer.Typer(no_args_is_help=True, help="Work scheduling posture; measured admission sizes all work.")

    @wip_group.command(name="show")
    def show() -> None:
        """Show the work scheduling posture and the headless admission status."""
        from teatree.utils.django_bootstrap import ensure_django

        ensure_django()
        from teatree.core.admission.measured_runtime import report_only
        from teatree.core.agent_admission import headless_admission_status
        from teatree.loop.phases.orchestrate import WIP

        typer.echo(WIP)
        with report_only():
            typer.echo(headless_admission_status().line())

    overlay_app.add_typer(wip_group, name="wip")
