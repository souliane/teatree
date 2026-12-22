from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CHANGED_PATHS_UNAVAILABLE
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.uncleared_merge import merge_without_clear
from teatree.core.models import MergeAudit, MergeClear
from teatree.utils.pr_ref import PrRef
from tests.teatree_core.conftest import record_owned_pr_for_test, seed_merge_safe_verdict

SLUG = "acme/widget"
HEAD = "a" * 40
MERGED = "b" * 40
REF = PrRef(slug=SLUG, pr_id=17)


class TestUnclearedMerge(TestCase):
    def test_audit_records_the_post_merge_forge_checks_status(self) -> None:
        record_owned_pr_for_test(slug=SLUG, pr_id=17, head_sha=HEAD)
        seed_merge_safe_verdict(slug=SLUG, pr_id=17, sha=HEAD)
        with (
            patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
        ):
            query.return_value.required_checks_status.return_value = "pending"
            query.return_value.backend.current_user.return_value = "merge-bot"
            merge_without_clear(ref=REF, expected_head_oid=HEAD)
        audit = MergeAudit.objects.get(merged_sha=MERGED)
        assert audit.required_checks_status == "pending"
        assert audit.forge_account == "merge-bot"
        clear = MergeClear.objects.get(slug=SLUG, pr_id=17)
        assert clear.actor_kind == MergeClear.ActorKind.FACTORY_LOOP
        assert clear.delegation == "solo_overlay_sweep"
        assert clear.merge_forge_account == "merge-bot"

    def test_a_diff_whose_paths_cannot_be_read_is_refused_before_anything_is_merged(self) -> None:
        for unread in ([], [CHANGED_PATHS_UNAVAILABLE]):
            with (
                self.subTest(unread=unread),
                patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED) as merge,
                patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
            ):
                query.return_value.pr_changed_paths.return_value = unread
                with pytest.raises(MergePreconditionError, match="merge shape"):
                    merge_without_clear(ref=REF, expected_head_oid=HEAD)
                merge.assert_not_called()

    def test_retry_does_not_duplicate_the_audit(self) -> None:
        record_owned_pr_for_test(slug=SLUG, pr_id=17, head_sha=HEAD)
        seed_merge_safe_verdict(slug=SLUG, pr_id=17, sha=HEAD)
        with (
            patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
        ):
            query.return_value.required_checks_status.return_value = "green"
            query.return_value.backend.current_user.return_value = "merge-bot"
            assert merge_without_clear(ref=REF, expected_head_oid=HEAD) == MERGED
            assert merge_without_clear(ref=REF, expected_head_oid=HEAD) == MERGED
        assert MergeAudit.objects.filter(merged_sha=MERGED).count() == 1

    def test_missing_verdict_is_refused_before_anything_is_merged(self) -> None:
        with (
            patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED) as merge,
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
        ):
            query.return_value.backend.current_user.return_value = "merge-bot"
            with pytest.raises(MergePreconditionError, match="no merge-safe review"):
                merge_without_clear(ref=REF, expected_head_oid=HEAD)
        merge.assert_not_called()
        assert not MergeAudit.objects.filter(merged_sha=MERGED).exists()

    def test_post_hook_failure_does_not_report_the_forge_merge_as_refused(self) -> None:
        seed_merge_safe_verdict(slug=SLUG, pr_id=17, sha=HEAD)
        failure = RuntimeError("db unavailable")
        with (
            patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
            patch("teatree.core.merge.uncleared_merge.record_merge_and_advance", side_effect=failure),
        ):
            query.return_value.required_checks_status.return_value = "green"
            query.return_value.backend.current_user.return_value = "merge-bot"
            assert merge_without_clear(ref=REF, expected_head_oid=HEAD) == MERGED
        assert not MergeAudit.objects.filter(merged_sha=MERGED).exists()
        assert not MergeClear.objects.filter(slug=SLUG, pr_id=17).exists()
