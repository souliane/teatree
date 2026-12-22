from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import PullRequest, Ticket
from teatree.merge_gates.merge_train import TrainStanding, left_for_changed_text, read_train
from teatree.utils.pr_ref import PrRef
from tests._fake_gitlab_merge_request import HEAD, FakeMergeRequest, factory_joins

_SLUG = "example-group/example-product"
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/12"
_SIBLING_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/13"


def _riding(url: str, car_id: int) -> FakeMergeRequest:
    return FakeMergeRequest(url, merge_trains=True, train_status="idle", train_car_id=car_id)


class TestTheFactorysCarOnTheTrain(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        for url, iid in ((_URL, 12), (_SIBLING_URL, 13)):
            PullRequest.objects.create(ticket=ticket, url=url, repo=_SLUG, iid=str(iid))
        factory_joins(PrRef(_SLUG, 12, "gitlab"), HEAD, "feat: a change", car="501")

    def test_a_car_replaced_before_the_cancel_runs_is_left_on_the_train(self) -> None:
        riding = _riding(_URL, 502)

        signal = left_for_changed_text(riding, _URL, "its text changed")

        assert signal.kind == "factory_followup.on_train"
        assert riding.writes == []

    def test_the_factorys_car_whose_live_text_cannot_be_read_leaves_the_train(self) -> None:
        assert read_train(_riding(_URL, 501), {"title": None}, HEAD).standing is TrainStanding.TEXT_CHANGED

    def test_a_changed_text_still_takes_the_first_car_off_after_the_tickets_other_request_joined(self) -> None:
        factory_joins(PrRef(_SLUG, 13, "gitlab"), "c" * 40, "feat: the sibling", car="777")

        assert read_train(_riding(_URL, 501), {"title": "feat: edited"}, HEAD).standing is TrainStanding.TEXT_CHANGED
        sibling = read_train(_riding(_SIBLING_URL, 777), {"title": "feat: the sibling"}, "c" * 40)
        assert (sibling.standing, sibling.changed_under_another_car) == (TrainStanding.RIDING, False)

    def test_reading_the_train_reports_a_changed_text_under_another_car_and_sends_nothing(self) -> None:
        with patch("teatree.core.notify.notify_user_outcome") as told:
            read = read_train(_riding(_URL, 502), {"title": "feat: edited"}, HEAD)

        assert (read.standing, read.changed_under_another_car) == (TrainStanding.RIDING, True)
        told.assert_not_called()

    def test_a_factory_join_whose_car_is_unknown_is_never_read_as_a_persons_car(self) -> None:
        factory_joins(PrRef(_SLUG, 12, "gitlab"), HEAD, "feat: a change", car="")

        unknown, off = TrainStanding.OWN_CAR_UNKNOWN, FakeMergeRequest(_URL, merge_trains=True)
        for title, changed in (("feat: a change", False), ("feat: edited", True)):
            read = read_train(_riding(_URL, 501), {"title": title}, HEAD)
            assert (read.standing, read.changed_under_another_car) == (unknown, changed)
            assert "joined the merge train" in read.detail
        scheduled = read_train(off, {"merge_when_pipeline_succeeds": True}, HEAD)
        assert scheduled.standing is unknown
        assert "scheduled it for the merge train" in scheduled.detail
        assert read_train(off, {}, HEAD).standing is TrainStanding.OFF_TRAIN
        assert read_train(_riding(_URL, 501), {"title": "feat: edited"}, "b" * 40).standing is TrainStanding.RIDING

    def test_a_record_of_another_head_says_nothing_of_the_text(self) -> None:
        read = read_train(_riding(_URL, 502), {"title": "feat: other"}, "b" * 40)

        assert (read.standing, read.changed_under_another_car) == (TrainStanding.RIDING, False)
