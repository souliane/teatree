# test-path: cross-cutting — the personal merge rule, the recorded orders and the GitHub merge write.
"""An admin's order for the head on the pull request merges with ``merge``; any other needs ``merge_unattended``."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from django.contrib.auth import get_user_model

from teatree.core.models import ConfigSetting
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from tests._declared_repos import STANDARD_ACTIONS, declaring, entry
from tests.teatree_forge_writes.test_personal_merge_rule_github import (
    HEAD,
    MERGED,
    OWNER,
    PR_URL,
    SLUG,
    _PersonalGitHubInstance,
    review,
)

ATTENDED = tuple(action for action in STANDARD_ACTIONS if action != "merge_unattended")
PUSHED = datetime(2026, 12, 23, 3, 6, 39, tzinfo=UTC)
ACTIVITY = f"/repos/{SLUG}/activity?ref=refs/heads/dev/smoke&per_page=100"
BY_THE_OWNER_IN_CHAT = "slack-listener:U0THEOWNER"


def _push(head: str, at: datetime) -> dict[str, object]:
    return {"after": head, "timestamp": at.isoformat(), "activity_type": "push", "ref": "refs/heads/dev/smoke"}


class _RepositoryWithoutUnattendedMerges(_PersonalGitHubInstance):
    def setUp(self) -> None:
        super().setUp()
        self.grant(ATTENDED)
        self.pushes([_push(HEAD, PUSHED), _push("9" * 40, PUSHED - timedelta(hours=2))])

    def grant(self, actions: Sequence[str]) -> None:
        self.enterContext(
            declaring([entry("factory", SLUG, forge="github", actions=list(actions))], factory_repo="factory")
        )

    def pushes(self, activity: list[dict[str, object]]) -> None:
        self.github.answer("GET", ACTIVITY, activity)

    def order_by(self, person: str = BY_THE_OWNER_IN_CHAT, *, at: datetime = PUSHED + timedelta(minutes=1)) -> None:
        OwnerGrant.objects.record(
            quote=f"Merge {PR_URL}",
            source="dashboard:1.1",
            recorded_by=person,
            scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=PR_URL),
            witness=GrantWitness(said_at=at, quote_found=True),
        )


class TestAnOrderedMergeNeedsTheMergeAction(_RepositoryWithoutUnattendedMerges):
    def test_an_admins_order_for_the_head_on_the_pull_request_merges_it(self) -> None:
        self.order_by()

        assert self.merge() == MERGED
        [sent] = self.merge_sent()
        assert sent["sha"] == HEAD

    def test_an_order_an_admin_wrote_on_the_dashboard_counts_the_same(self) -> None:
        get_user_model().objects.filter(username="the-owner-person").update(is_staff=True)
        self.order_by(f"gitlab:{OWNER}")

        assert self.merge() == MERGED

    def test_without_the_merge_action_the_order_merges_nothing(self) -> None:
        self.grant([action for action in ATTENDED if action != "merge"])
        self.order_by()

        self.refused(saying="merge is refused on")

    def test_a_newer_order_by_someone_else_takes_nothing_from_the_admins(self) -> None:
        self.order_by()
        self.order_by("cli", at=PUSHED + timedelta(minutes=5))

        assert self.merge() == MERGED


class TestAMergeNoAdminOrderedAtThisHeadNeedsTheUnattendedAction(_RepositoryWithoutUnattendedMerges):
    def test_a_colleagues_approval_alone_is_no_order(self) -> None:
        self.reviews = [review("a-colleague")]

        self.refused(saying="merge_unattended is refused on")

    def test_an_order_given_before_the_head_was_pushed_is_for_another_head(self) -> None:
        self.order_by(at=PUSHED - timedelta(minutes=1))

        self.refused(saying="no admin ordered it at aaaaaaaa.*merge_unattended is refused on")

    def test_a_head_that_left_and_came_back_after_the_order_needs_a_new_order(self) -> None:
        self.pushes([_push(HEAD, PUSHED + timedelta(hours=1)), _push("9" * 40, PUSHED), _push(HEAD, PUSHED)])
        self.order_by()

        self.refused(saying="merge_unattended is refused on")

    def test_an_order_recorded_by_anybody_but_an_admin_counts_as_none(self) -> None:
        colleague = get_user_model().objects.create(username="a-colleague")
        OperatorIdentity.objects.create(user=colleague, platform="gitlab", handle="a-colleague")
        for person in ("gitlab:a-colleague", "gitlab:nobody-registered", "slack-listener:U0COLLEAGUE", "cli"):
            with self.subTest(person=person):
                OwnerGrant.objects.all().delete()
                self.order_by(person)
                self.refused(saying="merge_unattended is refused on")

    def test_a_push_time_github_does_not_give_leaves_the_order_without_a_head(self) -> None:
        self.pushes([_push("9" * 40, PUSHED)])
        self.order_by()

        self.refused(saying="merge_unattended is refused on")

    def test_with_the_unattended_action_an_order_needs_no_push_time(self) -> None:
        self.grant(STANDARD_ACTIONS)
        self.pushes([])
        self.order_by()

        assert self.merge() == MERGED


class TestWhatHoldsEveryMergeStillHoldsAnOrderedOne(_RepositoryWithoutUnattendedMerges):
    def setUp(self) -> None:
        super().setUp()
        self.order_by()

    def test_an_open_thread_a_change_request_and_checks_that_are_not_green_hold_it(self) -> None:
        with self.subTest("an open thread"):
            self.open_threads = True
            self.refused(saying="a review thread is unresolved")
            self.open_threads = False
        with self.subTest("a change request"):
            self.reviews = [review("a-colleague", "CHANGES_REQUESTED")]
            self.refused(saying="asked for changes")
            self.reviews = []
        with self.subTest("a release branch"):
            ConfigSetting.objects.set_value("pin_release_branch_prefixes", ["dev/"])
            self.refused(saying="it is a pin or release request")
            ConfigSetting.objects.set_value("pin_release_branch_prefixes", [])
        with self.subTest("checks"):
            self.query.required_checks_status = lambda: "failed"
            self.refused(saying="failed")
