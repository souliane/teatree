from django.test import TestCase

from teatree.core.factory.report import ReportKind
from teatree.core.merge.train_scan import factory_join, joined_by_the_factory, own_car_unknown, record_factory_join
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.utils.pr_ref import PrRef
from tests._fake_gitlab_merge_request import factory_joins

_SLUG = "Example-Group/example-product"
_REF = PrRef(_SLUG, 12, "gitlab")
_SIBLING = PrRef(_SLUG, 13, "gitlab")
_HEAD = "a" * 40


def _unknown_car_rows() -> list[KnownIssue]:
    return list(KnownIssue.objects.open().filter(kind=ReportKind.OWN_TRAIN_CAR_UNKNOWN))


class TestTheFactorysTrainJoin(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree")
        for ref in (_REF, _SIBLING):
            url = f"https://gitlab.com/{ref.slug}/-/merge_requests/{ref.pr_id}"
            PullRequest.objects.create(ticket=self.ticket, url=url, repo=ref.slug, iid=str(ref.pr_id))

    def test_the_car_read_after_the_join_is_the_factorys(self) -> None:
        factory_joins(_REF, _HEAD, "feat: a change", car="41")

        assert joined_by_the_factory(_REF, {"id": 41, "status": "fresh"})
        assert not joined_by_the_factory(_REF, {"id": 42, "status": "fresh"})
        assert not joined_by_the_factory(_REF, {"status": "fresh"})
        assert not joined_by_the_factory(_REF, None)

    def test_each_merge_request_of_one_ticket_keeps_its_own_join(self) -> None:
        factory_joins(_REF, _HEAD, "feat: a change", car="41")
        factory_joins(_SIBLING, "b" * 40, "feat: its sibling", car="42")

        assert joined_by_the_factory(_REF, {"id": 41})
        assert joined_by_the_factory(_SIBLING, {"id": 42})
        assert not joined_by_the_factory(_REF, {"id": 42})
        first = factory_join(_REF)
        assert first is not None
        assert first.head == _HEAD

    def test_a_project_path_spelled_in_another_case_names_the_same_join(self) -> None:
        factory_joins(_REF, _HEAD, "feat: a change", car="41")

        assert joined_by_the_factory(PrRef(_SLUG.lower(), 12, "gitlab"), {"id": 41})

    def test_a_join_with_no_car_makes_no_car_the_factorys(self) -> None:
        factory_joins(_REF, _HEAD, "feat: a change", car="")

        joined = factory_join(_REF)
        assert joined is not None
        assert (joined.head, joined.car) == (_HEAD, "")
        assert not joined_by_the_factory(_REF, {"status": "idle"})
        assert not joined_by_the_factory(_REF, {"id": 41})

    def test_a_later_join_that_identifies_its_car_clears_the_unknown_car_row(self) -> None:
        factory_joins(_REF, _HEAD, "feat: a change", car="")
        assert len(_unknown_car_rows()) == 1
        factory_joins(_REF, _HEAD, "feat: a change", car="41")
        assert not _unknown_car_rows()

    def test_a_record_of_the_shape_before_the_car_was_kept_makes_no_car_the_factorys(self) -> None:
        old = {"pr": f"{_SLUG}#12", "head": _HEAD, "digest": "the digest of the scanned text"}
        Ticket.objects.filter(pk=self.ticket.pk).update(extra={"merge_train_scanned_text": old})

        assert factory_join(_REF) is None
        factory_joins(_REF, _HEAD, "feat: a change", car="41")
        assert joined_by_the_factory(_REF, {"id": 41})

    def test_no_recorded_join_makes_no_car_the_factorys(self) -> None:
        assert factory_join(_REF) is None
        assert not joined_by_the_factory(_REF, {"id": 41})

    def test_a_request_no_ticket_holds_records_nothing_and_says_so(self) -> None:
        unheld = PrRef(_SLUG, 99, "gitlab")

        with self.assertLogs("teatree.core.merge.train_scan", "WARNING") as logged:
            factory_joins(unheld, _HEAD, "feat: a change", car="7")

        assert factory_join(unheld) is None
        assert any("merge_requests/99" in line for line in logged.output)

    def test_a_join_no_ticket_holds_says_it_stops_nothing(self) -> None:
        unheld = PrRef(_SLUG, 99, "gitlab")
        url = f"https://gitlab.com/{_SLUG}/-/merge_requests/99"

        with self.assertLogs("teatree.core.merge.train_scan", "WARNING"):
            said = record_factory_join(unheld, _HEAD, "feat: a change", url=url, riding_before="")

        assert not own_car_unknown(unheld, _HEAD)
        assert "stops" not in said
        assert "not recorded" in said
        assert not _unknown_car_rows()

    def test_the_unknown_car_row_clears_once_its_merge_request_is_merged_or_closed(self) -> None:
        for verdict in ("merged", "closed"):
            with self.subTest(verdict=verdict):
                PullRequest.objects.update(state=PullRequest.State.OPEN)
                for ref in (_REF, _SIBLING):
                    factory_joins(ref, _HEAD, "feat: a change", car="")
                assert len(_unknown_car_rows()) == 2

                assert PullRequest.objects.settle_forge_state(PullRequest.objects.get(iid="12"), verdict)

                [left] = _unknown_car_rows()
                assert left.fingerprint.endswith("#13")
