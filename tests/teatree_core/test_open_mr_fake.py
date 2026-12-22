# test-path: cross-cutting — pins the open-MR fake the clear tests share.
"""The fake that stands in for gitlab.com answers both merge reads."""

from teatree.core.merge import CodeHostQuery
from teatree.core.merge.head_read_diagnosis import landed_merge_commit
from teatree.utils.pr_ref import PrRef
from tests.teatree_core.conftest import OPEN_MR_HEAD, OpenMergeRequestClient


def test_the_open_mr_fake_answers_the_head_read_and_the_merge_state_read(
    opened_gitlab_forge: OpenMergeRequestClient,
) -> None:
    query = CodeHostQuery.for_ref(PrRef(slug="acme-eng/widget-api", pr_id=120, host_kind="gitlab"))

    assert query.live_head_sha() == OPEN_MR_HEAD
    assert query.pr_merge_state().state == "OPENED"
    assert landed_merge_commit(query) == ""
    assert set(opened_gitlab_forge.get_calls) == {"projects/acme-eng%2Fwidget-api/merge_requests/120"}
