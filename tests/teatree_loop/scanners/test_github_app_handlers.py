"""The App's lifecycle deliveries keep the installation ledger in step, and the drain admits as the receiver does."""

from importlib import import_module

from django.test import TestCase

from teatree.core.models import GitHubAppInstallation, IncomingEvent
from teatree.loop.scanners.event_reactions.router import reactions_for
from teatree.loop.scanners.github_app_handlers import on_installation, on_repositories
from teatree.loop.scanners.incoming_events import overlay_admits
from teatree.types import RawAPIDict
from tests import _github_deliveries as deliveries

#: The registered handlers, the App's ledger handlers among them, register when this module is imported.
REGISTERED_HANDLERS = import_module("teatree.loop.incoming_event_handling")

_APP = f"integration-{deliveries.APP_ID}"


def _stored(event_name: str, payload: RawAPIDict, *, signer: str = _APP, repo_key: str = "") -> IncomingEvent:
    return IncomingEvent.objects.create(
        source=IncomingEvent.Source.GITHUB,
        event_name=event_name,
        action=str(payload.get("action") or ""),
        signer=signer,
        repo_key=repo_key,
        payload_json=payload,
        idempotency_key=f"github:{event_name}:{payload.get('action')}:{IncomingEvent.objects.count()}",
    )


class TestTheLedgerFollowsTheAppsLifecycle(TestCase):
    def installation(self) -> GitHubAppInstallation:
        return GitHubAppInstallation.objects.get(installation_id=deliveries.INSTALLATION_ID)

    def test_an_installation_its_repositories_its_suspension_and_its_removal_reach_the_ledger(self) -> None:
        on_installation(_stored("installation", deliveries.installation("created")))
        assert (self.installation().pending_repo_ids, self.installation().active_repo_ids) == ([deliveries.REPO_ID], [])

        on_repositories(_stored("installation_repositories", deliveries.installation_repositories("added")))
        assert self.installation().pending_repo_ids == sorted([deliveries.REPO_ID, deliveries.OTHER_REPO_ID])

        on_repositories(_stored("installation_repositories", deliveries.installation_repositories("removed")))
        assert self.installation().pending_repo_ids == [deliveries.REPO_ID]

        on_installation(_stored("installation", deliveries.installation("suspend")))
        assert self.installation().suspended_at is not None
        on_installation(_stored("installation", deliveries.installation("unsuspend")))
        assert self.installation().suspended_at is None

        on_installation(_stored("installation", deliveries.installation("deleted")))
        assert not GitHubAppInstallation.objects.exists()

    def test_a_delivery_signed_by_no_app_changes_nothing(self) -> None:
        on_installation(_stored("installation", deliveries.installation("created"), signer="repository-1"))

        assert not GitHubAppInstallation.objects.exists()

    def test_the_lifecycle_deliveries_route_to_their_handlers(self) -> None:
        for event_name, action, handle in (
            ("installation", "created", on_installation),
            ("installation", "deleted", on_installation),
            ("installation_repositories", "added", on_repositories),
        ):
            with self.subTest(event=event_name, action=action):
                assert [reaction.handle for reaction in reactions_for("github", event_name, action)] == [handle]


class TestTheDrainAdmitsAnAppDeliveryAsTheReceiverDoes(TestCase):
    def test_only_a_confirmed_repository_s_app_delivery_or_a_delivery_of_no_app_is_handled(self) -> None:
        installation = GitHubAppInstallation.objects.observed(
            app_id=deliveries.APP_ID, installation_id=deliveries.INSTALLATION_ID, account_login="example-owner"
        )
        installation.add_pending([deliveries.REPO_ID])
        pull = deliveries.pull_request()
        repo_key = f"github:{deliveries.REPO_ID}"

        assert not overlay_admits(_stored("pull_request", pull, repo_key=repo_key))
        assert overlay_admits(
            _stored("pull_request", pull, signer=f"repository-{deliveries.REPO_ID}", repo_key=repo_key)
        )

        installation.confirm([deliveries.REPO_ID], reported_by_github=[deliveries.REPO_ID])
        assert overlay_admits(_stored("pull_request", pull, repo_key=repo_key))
