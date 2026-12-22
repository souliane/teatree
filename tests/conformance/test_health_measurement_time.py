"""The health CLI renders the measurement time supplied by the registry."""

import json
from datetime import UTC, datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command

from teatree.core.factory.operational_health import HealthReport, HealthStatus


def test_the_command_never_dates_a_registry_verdict_itself() -> None:
    measured = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    report = HealthReport(HealthStatus.GREEN, (), measured_at=measured)
    human, machine = StringIO(), StringIO()
    with patch("teatree.core.management.commands.health.reconcile_health", return_value=report):
        call_command("health", "show", stderr=human, stdout=StringIO())
        call_command("health", "show", "--json", stdout=machine, stderr=StringIO())
    assert "measured 2026-01-02T03:04:05Z" in human.getvalue()
    assert datetime.fromisoformat(json.loads(machine.getvalue())["measured_at"]) == measured
