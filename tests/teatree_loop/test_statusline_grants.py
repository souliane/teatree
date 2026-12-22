"""The loop line counts the last day's unverified owner-grant uses, and a failed read drops only that clause."""

import datetime as dt

import django.test
from django.utils import timezone

from teatree.loop.statusline_grants import AUDIT_WINDOW, unverified_grant_clause
from tests.factories import OwnerGrantUseFactory


class TestTheUnverifiedGrantClause(django.test.TestCase):
    def test_a_verified_use_adds_no_clause(self) -> None:
        OwnerGrantUseFactory(verified=True)

        assert unverified_grant_clause() == ""

    def test_one_unverified_use_reads_in_the_singular(self) -> None:
        OwnerGrantUseFactory(verified=False)

        assert unverified_grant_clause() == "1 unverified grant use"

    def test_several_unverified_uses_read_in_the_plural(self) -> None:
        OwnerGrantUseFactory.create_batch(2, verified=False)

        assert unverified_grant_clause() == "2 unverified grant uses"

    def test_a_use_older_than_the_audit_window_is_not_counted(self) -> None:
        OwnerGrantUseFactory(verified=False, used_at=timezone.now() - AUDIT_WINDOW - dt.timedelta(minutes=1))

        assert unverified_grant_clause() == ""


def test_an_unreadable_store_drops_the_clause_instead_of_raising() -> None:
    # No DB access here, so the count genuinely fails, as on a box whose control DB is unreachable.
    assert unverified_grant_clause() == ""
