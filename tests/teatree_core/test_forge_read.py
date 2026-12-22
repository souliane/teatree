"""A forge reading counts as a read only when it is a verdict, never the unknown a failure maps to."""

from django.test import TestCase

from teatree.backends.issue_close import UNKNOWN_VERDICT, IssueCloseVerdict
from teatree.core.backend_protocols import IssueOpenState, PrOpenState
from teatree.core.forge_read import FORGE_READ_KEY, is_definite, last_forge_read, record_forge_reads
from tests.factories import TicketFactory


class IsDefiniteTestCase(TestCase):
    def test_unknown_states_are_not_verdicts(self) -> None:
        assert [is_definite(PrOpenState.UNKNOWN), is_definite(UNKNOWN_VERDICT), is_definite("unknown")] == [
            False,
            False,
            False,
        ]

    def test_open_merged_and_closed_are_verdicts(self) -> None:
        verdicts = [PrOpenState.OPEN, PrOpenState.MERGED, IssueCloseVerdict(IssueOpenState.CLOSED), "closed"]

        assert all(is_definite(verdict) for verdict in verdicts)

    def test_a_false_completion_read_is_not_a_verdict_because_a_failed_fetch_also_answers_false(self) -> None:
        done, not_done = True, False

        assert (is_definite(done), is_definite(not_done)) == (True, False)


class RecordForgeReadsTestCase(TestCase):
    def test_stamps_only_the_named_tickets(self) -> None:
        read, unread = TicketFactory(), TicketFactory()

        record_forge_reads([read.pk, None])

        read.refresh_from_db()
        unread.refresh_from_db()
        assert last_forge_read(read.extra) is not None
        assert FORGE_READ_KEY not in (unread.extra or {})
