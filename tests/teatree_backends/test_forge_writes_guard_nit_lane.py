from unittest.mock import patch

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.review.nit_lane import WITHHELD, NitPoint, track_nits
from tests._forge_write_kit import BOT, DIFF_FILE, HEAD_SHA, MR_IID, TOKEN, FakeReviewedMergeRequest, web_url
from tests._second_opinion_kit import second_opinion_allows
from tests.teatree_forge_writes.test_forge_writes_guard import GuardCase

DIFF = "@@ -1,2 +1,4 @@\n keep\n+added one\n+added two\n keep\n"
TWO_POINTS = (NitPoint(DIFF_FILE, 2, "name it for what it holds"), NitPoint(DIFF_FILE, 3, "drop the extra guard"))


class NitLaneThroughTheGuardTests(GuardCase):
    fake_gitlab = FakeReviewedMergeRequest
    gitlab: FakeReviewedMergeRequest

    def setUp(self) -> None:
        super().setUp()
        self.gitlab.diff = DIFF
        self.enterContext(second_opinion_allows())
        self.enterContext(patch("teatree.approvals.self_maintained.owner_voice_forbidden_on", return_value=False))
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value=None))
        self.enterContext(patch("teatree.core.self_forge_identities.self_identity_set", return_value={BOT}))
        self.host = GitLabCodeHost(client=GitLabAPI(token=TOKEN))

    def test_the_factorys_own_merge_request_takes_no_nit_write(self) -> None:
        receipt = track_nits(
            host=self.host, pr_url=web_url("merge_requests", MR_IID), head_sha=HEAD_SHA, points=TWO_POINTS
        )

        assert receipt.thread_ids == (WITHHELD, WITHHELD)
        assert (self.gitlab.threads, self.gitlab.issues) == ([], {})
