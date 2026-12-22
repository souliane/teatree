from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.self_improve_firing import SelfImproveFiring


class TestFindingSeverityMigrations(TransactionTestCase):
    def test_existing_findings_use_the_shared_scale_after_upgrade(self) -> None:
        before = [("core", "0011_attempt_outcome_recorded_at")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        historical_firing = apps.get_model("core", "SelfImproveFiring")
        for severity in ("warn", "info", "error", "critical"):
            historical_firing.objects.create(detector="example", dedup_key=severity, severity=severity)
        historical_issue = apps.get_model("core", "KnownIssue")
        historical_issue.objects.create(
            fingerprint="wait",
            severity="critical",
            kind="access_refused",
            summary=(
                "The model provider refused a run (weekly limit). "
                "Effect: the work on that lane waits and starts again at 2030-01-01 08:00 UTC. Fix: nothing."
            ),
        )
        historical_issue.objects.create(
            fingerprint="refusal",
            severity="critical",
            kind="access_refused",
            summary="The model provider refused a run (credential expired). Effect: work stopped. Fix: renew it.",
        )

        MigrationExecutor(connection).migrate(latest)

        assert dict(SelfImproveFiring.objects.values_list("dedup_key", "severity")) == {
            "warn": "warning",
            "info": "info",
            "error": "error",
            "critical": "critical",
        }
        assert dict(KnownIssue.objects.values_list("fingerprint", "severity")) == {
            "wait": "info",
            "refusal": "critical",
        }
