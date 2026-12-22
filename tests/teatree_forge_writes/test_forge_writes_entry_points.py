"""The bot's squash-bound merge and approval body, driven through the real guard, never reach a ruled repository."""

import pytest

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc
from teatree.cli.review.post_impl import approve_impl
from teatree.cli.review.service import ReviewService
from teatree.core.backend_protocols import PrMessage
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from teatree.utils.repo_argument import DOT_SEGMENT_REFUSAL
from tests._forge_write_kit import FakeGitLab
from tests._merge_request_detail import open_merge_request
from tests.teatree_forge_writes.test_forge_writes_rest_rules import BOT_TOKEN, FACTORY, RULED, RuleCase

RULED_SLUG = "example-group/example-product"
FACTORY_SLUG = "example-group/tooling/example-factory"
CLIMB_SLUG = f"{FACTORY_SLUG}/../{RULED_SLUG}"
CLIMB_ENCODED = f"{FACTORY}/../{RULED}"
BASE_URL = "https://gitlab.com/api/v4"
HEAD = "a" * 40
MESSAGE = PrMessage(title="feat(x): change [none] (https://example.test/t/1)", body="body")


class ApprovedByTheBot(FakeGitLab):
    def _answer(self, method: str, route: str, payload: dict[str, object]) -> object:
        if method == "GET" and route.endswith("/approvals"):
            return {"approved_by": [{"user": {"username": self.login}}]}
        return super()._answer(method, route, payload)

    def _item(self, kind: str, iid: int) -> dict[str, object]:
        item = super()._item(kind, iid)
        return item | open_merge_request() if kind == "merge_requests" else item


class TestTheEntryPointsCannotSkipTheGuard(RuleCase):
    def setUp(self) -> None:
        super().setUp()
        self.gitlab = self.enterContext(ApprovedByTheBot())

    def _api(self) -> GitLabAPI:
        return GitLabAPI(token=BOT_TOKEN, base_url=BASE_URL)

    def test_the_squash_bound_merge_steered_into_a_ruled_repository_by_a_dot_segment_sends_nothing(self) -> None:
        rpc = GitLabApiMergeRpc(self._api())

        refused = rpc.merge_pr_squash_bound(slug=CLIMB_SLUG, pr_id=7, expected_head_oid=HEAD, message=MESSAGE)

        assert refused.returncode == 1
        assert "no merge" in refused.stderr
        assert self.gitlab.requests == []

    def test_the_approval_body_steered_into_a_ruled_repository_by_a_dot_segment_sends_nothing(self) -> None:
        service = ReviewService(BOT_TOKEN, repo=FACTORY_SLUG, api=self._api(), base_url="https://gitlab.com")

        message, code = approve_impl(service, FACTORY_SLUG, 7, encoded=CLIMB_ENCODED)

        assert (message, code) == (f"Not approved !7: {DOT_SEGMENT_REFUSAL}; nothing was written", 1)
        assert self.gitlab.requests == []
        assert not ForgeWrite.objects.exists()

    def test_the_bots_squash_bound_merge_of_a_ruled_repository_is_refused_and_sends_nothing(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"):
            GitLabApiMergeRpc(self._api()).merge_pr_squash_bound(
                slug=RULED_SLUG, pr_id=7, expected_head_oid=HEAD, message=MESSAGE
            )

        assert self.gitlab.writes == []
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED, kind="merge").count() == 1

    def test_the_bots_approval_of_a_ruled_repository_is_refused_and_sends_nothing(self) -> None:
        service = ReviewService(BOT_TOKEN, repo=RULED_SLUG, api=self._api(), base_url="https://gitlab.com")

        with pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"):
            approve_impl(service, RULED_SLUG, 7, encoded=RULED)

        assert self.gitlab.writes == []
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED, kind="approve").count() == 1


GRAPHQL_MUTATION = f'mutation {{ mergeRequestAccept(input: {{projectPath: "{RULED_SLUG}", iid: "7"}}) {{ errors }} }}'
GRAPHQL_MUTATIONS = {
    "first": GRAPHQL_MUTATION,
    "after a comment": "# accept\n" + GRAPHQL_MUTATION,
    "after a fragment": "fragment F on MergeRequest { iid }\n" + GRAPHQL_MUTATION,
    "after a comma": "," + GRAPHQL_MUTATION,
    "spelled in capitals": GRAPHQL_MUTATION.replace("mutation", "MUTATION", 1),
}
GRAPHQL_READS = {
    "plain": "query { currentUser { id } }",
    "naming the word in a comment": "# no mutation here\nquery { currentUser { id } }",
    "naming the word in a string": 'query { project(fullPath: "mutation") { id } }',
}


class TestAGraphqlMutationCannotSkipTheGuard(RuleCase):
    def _api(self) -> GitLabAPI:
        return GitLabAPI(token=BOT_TOKEN, base_url=BASE_URL)

    def test_a_mutation_naming_no_repository_is_recorded_and_refused_wherever_it_sits_in_the_document(self) -> None:
        refused = ForgeWrite.objects.filter(kind="graphql_mutation", status=ForgeWrite.Status.REFUSED)
        for placement, document in GRAPHQL_MUTATIONS.items():
            rows = refused.count()
            with self.subTest(placement):
                with pytest.raises(ForgeWriteRefusedError, match="is refused on the target repository"):
                    self._api().graphql(document)

                assert refused.count() == rows + 1

        assert self.gitlab.writes == []

    def test_a_read_query_is_sent_without_a_ledger_row_even_when_it_names_the_word(self) -> None:
        for shape, query in GRAPHQL_READS.items():
            with self.subTest(shape):
                self._api().graphql(query)

        assert len(self.gitlab.writes) == len(GRAPHQL_READS)
        assert not ForgeWrite.objects.exists()
