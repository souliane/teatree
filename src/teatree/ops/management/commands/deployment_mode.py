"""``python -m teatree deployment_mode`` — record this instance's mode at first init, or change the record.

Every role's start check compares the setting with this record (:mod:`teatree.deployment_mode_record`).
"""

from typing import NoReturn

from django_typer.management import TyperCommand, command, initialize

from teatree.core.models import DeploymentModeRecord
from teatree.deploy_roles import EX_USAGE
from teatree.deployment_mode import AFTER_CHANGE, DeploymentMode, current, start_refusal


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """The deployment mode recorded in the control database: record it at first init, or change it."""

    @command()
    def record(self) -> None:
        """Record the setting's mode when nothing is recorded yet; refuse a setting the record disagrees with."""
        try:
            mode = current()
        except ValueError as exc:
            self._refuse(str(exc))
        recorded = DeploymentModeRecord.objects.record_first(mode)
        if refusal := start_refusal(recorded):
            self._refuse(refusal)
        self.stdout.write(f"deployment-mode: recorded {recorded}")

    @command()
    def change(self, mode: DeploymentMode) -> None:
        """Record MODE in place of the recorded one; then set the setting to it and restart the roles."""
        previous = DeploymentModeRecord.objects.change_to(mode)
        changed = f"the record changed from {previous or 'nothing'} to {mode}"
        self.stdout.write(f"deployment-mode: {changed}; {AFTER_CHANGE.format(mode=mode)}")

    def _refuse(self, reason: str) -> NoReturn:
        self.stderr.write(f"deployment-mode: FATAL {reason}")
        raise SystemExit(EX_USAGE)
