from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.answering.work_item_filing import file_work_item
from teatree.core.backend_factory import OverlayBackends
from teatree.core.overlay_loader import get_overlay
from teatree.loop.domain_jobs import _followup_jobs_for_overlay
from teatree.loop.scanners.review_request_send import ReviewRequestSendScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.work_item_routing import ABOUT_FACTORY
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT
from tests.teatree_ticket_intake.test_work_item_routing import _RecordingHost, answering_task

pytestmark = pytest.mark.usefixtures("factory_scene")

_CORE_PICK = "core-owner/core-repo"


def _filed_in(overlay: str, **envelope: object) -> str:
    host = _RecordingHost()
    with patch("teatree.core.answering.work_item_filing.route_forge_write", side_effect=lambda **kw: kw["text"]):
        file_work_item(
            answering_task(overlay),
            {"title": "A request", "body": "The loop stalls.", **envelope},
            host=host,
            repo_for=lambda title, body: _CORE_PICK,
        )
    return host.filed_in[0]


class TestAFactoryFlaggedRequestIsFiledInTheFactoryRepo(TestCase):
    def test_the_overlay_that_routes_by_content_picks_the_factory_repo(self) -> None:
        assert _filed_in(FACTORY_OVERLAY, **{ABOUT_FACTORY: True}) == FACTORY_PROJECT

    def test_without_the_hook_the_core_picker_decides(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "filing_repo_for", None):
            assert _filed_in(FACTORY_OVERLAY, **{ABOUT_FACTORY: True}) == _CORE_PICK

    def test_a_ticket_of_another_overlay_is_filed_where_core_picks(self) -> None:
        assert _filed_in("t3-another", **{ABOUT_FACTORY: True}) == _CORE_PICK

    def test_a_ticket_without_an_overlay_is_filed_where_core_picks(self) -> None:
        assert _filed_in("", **{ABOUT_FACTORY: True}) == _CORE_PICK


def _follow_up_scanner_types(name: str) -> set[type]:
    backend = OverlayBackends(
        name=name,
        hosts=(MagicMock(),),
        messaging=MagicMock(),
        identities=("the-owner",),
        overlay=get_overlay(FACTORY_OVERLAY),
    )
    with patch("teatree.loop.colleague_selection.colleague_action_allowed", return_value=True):
        return {type(job.scanner) for job in _followup_jobs_for_overlay(backend)}


class TestTheOverlayThatPostsItsOwnFirstReviewRequestsDropsCoresSender(TestCase):
    def test_core_sends_nothing_for_that_overlay(self) -> None:
        assert ReviewRequestSendScanner not in _follow_up_scanner_types(FACTORY_OVERLAY)

    def test_without_the_hook_core_sends(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "posts_first_review_requests", None):
            assert ReviewRequestSendScanner in _follow_up_scanner_types(FACTORY_OVERLAY)

    def test_another_overlay_keeps_cores_sender_even_when_backed_by_this_overlay_instance(self) -> None:
        assert ReviewRequestSendScanner in _follow_up_scanner_types("t3-another")
