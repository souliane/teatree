"""A ticket's merge record names the request it settles on and the other merges of the same poll, never a stale one."""

from django.test import TestCase

from teatree.core.merge.forge_merge_record import ALSO_MERGED_KEY, EVIDENCE_KEY, ForgeMerge
from teatree.core.models import Ticket
from teatree.utils.pr_ref import PrRef


def _merge(pr_id: int, sha_digit: str) -> ForgeMerge:
    ref = PrRef(slug="example-group/example-product", pr_id=pr_id, host_kind="gitlab", host="gitlab.com")
    return ForgeMerge(ref, sha_digit * 40, "alice", "2026-12-09T07:41:02.000Z")


class TestALaterRecordOfTheSameRequestNamesOnlyTheMergesItSaw(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree")
        self.first, self.second = _merge(9, "c"), _merge(10, "d")

    def _recorded(self) -> dict[str, object]:
        self.ticket.refresh_from_db()
        return self.ticket.extra[EVIDENCE_KEY]

    def test_the_same_request_recorded_alone_after_a_poll_of_two_drops_the_other(self) -> None:
        assert ForgeMerge.record_all(self.ticket, [self.first, self.second])

        assert ForgeMerge.record_all(self.ticket, [self.first])

        recorded = self._recorded()
        assert recorded["pr_id"] == 9
        assert ALSO_MERGED_KEY not in recorded

    def test_the_same_poll_recorded_again_changes_nothing(self) -> None:
        assert ForgeMerge.record_all(self.ticket, [self.first, self.second])

        assert not ForgeMerge.record_all(self.ticket, [self.first, self.second])

        assert self._recorded()[ALSO_MERGED_KEY] == [self.second.evidence()]
