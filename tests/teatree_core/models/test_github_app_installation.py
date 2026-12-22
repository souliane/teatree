"""GitHubAppInstallation: only ``confirm`` raises a repository to active, every other writer narrows."""

from django.test import TestCase

from teatree.core.models import GitHubAppInstallation
from teatree.core.models.github_app_installation import Lifecycle

APP = 7
INSTALLATION = 70


class InstallationTestCase(TestCase):
    def setUp(self) -> None:
        self.installation = GitHubAppInstallation.objects.observed(
            app_id=APP, installation_id=INSTALLATION, account_login="acme"
        )

    def admits(self, repo_id: int) -> bool:
        return GitHubAppInstallation.objects.admits(APP, repo_id)


class TestPendingNeverAdmits(InstallationTestCase):
    def test_a_repository_added_to_the_installation_is_pending_and_not_admitted(self) -> None:
        self.installation.add_pending([101, 102])

        assert (self.installation.pending_repo_ids, self.installation.active_repo_ids) == ([101, 102], [])
        assert not self.admits(101)

    def test_observing_the_same_installation_again_keeps_one_row(self) -> None:
        again = GitHubAppInstallation.objects.observed(app_id=APP, installation_id=INSTALLATION, account_login="acme-2")

        assert again.pk == self.installation.pk
        assert GitHubAppInstallation.objects.count() == 1
        assert again.account_login == "acme-2"

    def test_adding_an_active_repository_again_does_not_demote_it(self) -> None:
        self.installation.add_pending([101])
        self.installation.confirm([101], reported_by_github=[101])

        self.installation.add_pending([101])

        assert self.admits(101)


class TestConfirm(InstallationTestCase):
    def test_only_ids_that_are_pending_requested_and_reported_become_active(self) -> None:
        self.installation.add_pending([101, 102, 103])

        confirmed = self.installation.confirm([101, 102, 999], reported_by_github=[101, 103, 999])

        assert confirmed == [101]
        assert self.installation.active_repo_ids == [101]
        assert self.installation.pending_repo_ids == [102, 103]

    def test_an_id_that_was_never_pending_cannot_be_confirmed(self) -> None:
        assert self.installation.confirm([555], reported_by_github=[555]) == []
        assert not self.admits(555)


class TestNarrowing(InstallationTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.installation.add_pending([101, 102])
        self.installation.confirm([101], reported_by_github=[101])

    def test_removing_a_repository_drops_it_from_both_sets_at_once(self) -> None:
        self.installation.narrow([101, 102])

        assert (self.installation.active_repo_ids, self.installation.pending_repo_ids) == ([], [])
        assert not self.admits(101)

    def test_a_repository_removed_and_added_back_returns_as_pending(self) -> None:
        self.installation.narrow([101])
        self.installation.add_pending([101])

        assert (self.installation.active_repo_ids, self.installation.pending_repo_ids) == ([], [101, 102])
        assert not self.admits(101)

    def test_suspension_stops_admission_and_unsuspending_restores_only_the_confirmed_set(self) -> None:
        self.installation.suspend()
        assert not self.admits(101)

        self.installation.unsuspend()

        assert self.admits(101)
        assert not self.admits(102)

    def test_admission_is_scoped_to_the_app_that_owns_the_installation(self) -> None:
        assert not GitHubAppInstallation.objects.admits(APP + 1, 101)

    def test_deleting_the_installation_drops_its_repositories(self) -> None:
        self.installation.delete()

        assert not self.admits(101)


class TestDeliveryAdmission(InstallationTestCase):
    def admits_delivery(self, repo_key: str = "", lifecycle: Lifecycle | None = None, **changes: str) -> bool:
        facts = {"source": "github", "signer": f"integration-{APP}"} | changes
        return GitHubAppInstallation.objects.admits_delivery(**facts, repo_key=repo_key, lifecycle=lifecycle)

    def test_a_repo_less_app_delivery_is_handled_only_as_a_lifecycle_event_of_a_known_installation(self) -> None:
        cases = (
            ("installation suspend", Lifecycle("installation", "suspend", INSTALLATION), True),
            ("repositories added", Lifecycle("installation_repositories", "added", INSTALLATION), True),
            ("a new installation", Lifecycle("installation", "created", 71), True),
            ("an unknown installation", Lifecycle("installation", "suspend", 71), False),
            ("a message event", Lifecycle("issue_comment", "created", INSTALLATION), False),
            ("an unknown action", Lifecycle("installation", "renamed", INSTALLATION), False),
            ("no lifecycle facts", None, False),
        )
        for name, lifecycle, admitted in cases:
            with self.subTest(name):
                assert self.admits_delivery(lifecycle=lifecycle) is admitted

    def test_a_suspended_installation_takes_only_its_unsuspension_and_its_removal(self) -> None:
        self.installation.suspend()

        for action, admitted in (("unsuspend", True), ("deleted", True), ("new_permissions_accepted", False)):
            with self.subTest(action):
                assert self.admits_delivery(lifecycle=Lifecycle("installation", action, INSTALLATION)) is admitted
        assert not self.admits_delivery(lifecycle=Lifecycle("installation_repositories", "added", INSTALLATION))

    def test_a_repository_key_is_handled_only_when_well_formed_and_confirmed(self) -> None:
        self.installation.add_pending([101, 102])
        self.installation.confirm([101], reported_by_github=[101, 102])

        for repo_key, admitted in (("github:101", True), ("github:102", False), ("101", False), ("github:x", False)):
            with self.subTest(repo_key):
                assert self.admits_delivery(repo_key) is admitted

    def test_a_delivery_not_signed_by_an_app_passes_unchanged(self) -> None:
        assert self.admits_delivery(source="gitlab")
        assert self.admits_delivery(signer="")
        assert self.admits_delivery(signer="", repo_key="github:999")

    def test_a_delivery_as_it_arrived_or_was_stored_reads_its_lifecycle_from_its_payload(self) -> None:
        def admits(event: str, repo_key: str, payload: dict[str, object]) -> bool:
            return GitHubAppInstallation.objects.admits_payload(
                source="github", signer=f"integration-{APP}", event=event, repo_key=repo_key, payload=payload
            )

        assert admits("installation", "", {"action": "suspend", "installation": {"id": INSTALLATION}})
        assert not admits("installation", "", {"action": "suspend", "installation": {"id": "70"}})
        assert not admits("installation", "", {"action": "suspend"})
        assert not admits("pull_request", "github:101", {"installation": {"id": INSTALLATION}})
