"""The 0031 upgrade keeps every listed account as the instance owner's own and restamps past events from it."""

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from teatree.core.models import IncomingEvent, OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of

_BEFORE = ("core", "0033_dashboard_post_key")


class TestOnePersonIdentityStoreUpgrade(TransactionTestCase):
    def test_a_listed_account_becomes_the_owner_s_and_each_past_event_is_restamped_on_its_own_platform(self) -> None:
        owner = get_user_model().objects.create(username="owner", is_superuser=True, is_staff=True)
        colleague = get_user_model().objects.create(username="colleague")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            apps = executor.migrate([_BEFORE]).apps
            apps.get_model("core", "TrustedIdentity").objects.create(platform="slack", handle="U0THEOWNER")
            apps.get_model("core", "OperatorIdentity").objects.create(
                user_id=owner.pk, platform="gitlab", handle="the.owner"
            )
            apps.get_model("core", "OperatorIdentity").objects.create(
                user_id=colleague.pk, platform="slack", handle="U0COLLEAGUE"
            )
            events = apps.get_model("core", "IncomingEvent")
            for key, (source, actor, provenance) in enumerate(
                (
                    ("slack", "U0THEOWNER", "public"),
                    ("gitlab", "The.Owner", "public"),
                    ("github", "the.owner", "owner"),
                    ("slack", "U0COLLEAGUE", "owner"),
                    ("slack", "U0THEOWNER", "web"),
                )
            ):
                events.objects.create(source=source, actor=actor, provenance=provenance, idempotency_key=f"k{key}")
        finally:
            MigrationExecutor(connection).migrate(latest)

        assert OperatorIdentity.objects.filter(user=owner, platform="slack", handle="U0THEOWNER").exists()
        assert list(IncomingEvent.objects.order_by("idempotency_key").values_list("source", "actor", "provenance")) == [
            ("slack", "U0THEOWNER", "owner"),
            ("gitlab", "The.Owner", "owner"),
            ("github", "the.owner", "public"),
            ("slack", "U0COLLEAGUE", "public"),
            ("slack", "U0THEOWNER", "web"),
        ]

    def test_an_owner_who_holds_no_admin_role_becomes_an_admin_and_authorizes_with_the_listed_account(self) -> None:
        owner = get_user_model().objects.create(username="owner", is_superuser=True)
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            apps = executor.migrate([_BEFORE]).apps
            apps.get_model("core", "TrustedIdentity").objects.create(platform="slack", handle="U0THEOWNER")
        finally:
            MigrationExecutor(connection).migrate(latest)

        owner.refresh_from_db()
        assert dashboard_role_of(owner) is DashRole.ADMIN
        assert OperatorIdentity.objects.may_authorize("slack:U0THEOWNER")

    def test_a_listed_account_with_no_single_owner_to_hold_it_stops_the_upgrade(self) -> None:
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        apps = executor.migrate([_BEFORE]).apps
        apps.get_model("core", "TrustedIdentity").objects.create(platform="slack", handle="U0THEOWNER")
        try:
            with self.assertRaisesMessage(RuntimeError, "slack:U0THEOWNER name the instance owner"):
                MigrationExecutor(connection).migrate(latest)
        finally:
            apps.get_model("core", "TrustedIdentity").objects.all().delete()
            MigrationExecutor(connection).migrate(latest)
