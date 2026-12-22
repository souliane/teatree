"""The SQL forms of the review discharge and window reads answer what their Python forms answer."""

from django.test import TestCase

from teatree.core.modelkit.review_state import (
    REVIEW_WINDOW_KEY,
    armed_head_undischarged,
    review_discharged_at,
    review_window_after,
    review_window_start,
)
from teatree.core.models import Ticket

_EXTRAS = (
    {},
    {"reviewed_sha": ""},
    {"discharged_sha": "a"},
    {"reviewed_sha": "a"},
    {"reviewed_sha": "a", "discharged_sha": "a"},
    {"reviewed_sha": "a", "discharged_sha": "b"},
    {"reviewed_sha": "a", "last_review_state": "approved"},
    {"reviewed_sha": "a", "last_review_state": "reviewed_no_action"},
    {"reviewed_sha": "a", "last_review_state": "changes_requested"},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: 0},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: 12},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: "abc"},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: "12"},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: 12.5},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: True},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: None},
    {"reviewed_sha": "a", REVIEW_WINDOW_KEY: [12]},
)


class TestTheSqlFormsAgreeWithThePythonForms(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.extras = {
            Ticket.objects.create(issue_url=f"https://github.com/o/r/pull/{number}", extra=extra).pk: extra
            for number, extra in enumerate(_EXTRAS, start=1)
        }

    def test_an_armed_head_reads_undischarged_in_sql_exactly_when_it_is_set_and_not_done(self) -> None:
        in_sql = set(Ticket.objects.filter(armed_head_undischarged(), pk__in=self.extras).values_list("pk", flat=True))

        expected = {
            pk
            for pk, extra in self.extras.items()
            if (armed := extra.get("reviewed_sha")) and not review_discharged_at(extra, armed)
        }
        assert in_sql == expected
        assert 0 < len(expected) < len(self.extras)

    def test_the_review_window_reads_the_same_in_sql(self) -> None:
        rows = (
            Ticket.objects.filter(pk__in=self.extras).annotate(window=review_window_after()).values_list("pk", "window")
        )

        assert dict(rows) == {pk: review_window_start(extra) for pk, extra in self.extras.items()}
