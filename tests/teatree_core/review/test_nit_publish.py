"""A merge reads a head-bound receipt for each published advisory point."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import (
    has_nit_receipts,
    nit_publication_status,
    publish_nits,
    publish_nits_with_marker,
    publish_review_nits_with_recovery,
)

_PR_URL = "https://github.com/souliane/teatree/pull/9"
_HEAD = "a" * 40
_POINT = NitPoint("src/example.py", 8, "Rename the helper")


class TestNitPublish(TestCase):
    def test_empty_pr_url_is_refused_before_host_resolution(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            pytest.raises(NitLaneError, match="pull request URL"),
        ):
            publish_nits(ticket, "", _HEAD, (_POINT,))
        provider.assert_not_called()

    def test_publish_records_a_receipt_only_after_forge_readback(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        host = object()
        overlay = object()
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=overlay),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _HEAD),
            ) as track,
        ):
            provider.return_value.get_code_host_for_url.return_value = host
            assert not has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))
            publish_nits(ticket, _PR_URL, _HEAD, (_POINT,))

        track.assert_called_once_with(host=host, pr_url=_PR_URL, head_sha=_HEAD, points=(_POINT,))
        provider.return_value.get_code_host_for_url.assert_called_once_with(overlay, _PR_URL)
        assert has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))
        assert not has_nit_receipts(ticket, _PR_URL, "b" * 40, (_POINT,))
        assert not has_nit_receipts(ticket, _PR_URL, _HEAD, (NitPoint("src/example.py", 8, "Another nit"),))

    def test_a_colleague_pr_receipt_has_its_threads(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits", return_value=NitReceipt(("thread-1",), _HEAD)),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            publish_nits(ticket, _PR_URL, _HEAD, (_POINT,))

        assert has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))

    def test_a_post_the_gate_withholds_is_logged_and_left_pending_for_the_merge_gate(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        finding = Finding(severity="nit", kind="nit", summary="Rename the helper", file="src/example.py", line=8)
        blocked = OnBehalfPostBlockedError("o/r#9", "post_review_nit")
        with (
            patch("teatree.core.review.nit_publish._attributable_pr_url", return_value=_PR_URL),
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=blocked),
        ):
            refusal = publish_review_nits_with_recovery(ticket, _HEAD, [finding])

        assert refusal == ""
        assert nit_publication_status(ticket, _HEAD) == "pending"

    def test_failed_publication_never_stamps_a_receipt(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits", side_effect=RuntimeError("readback failed")),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            with pytest.raises(RuntimeError, match="readback failed"):
                publish_nits(ticket, _PR_URL, _HEAD, (_POINT,))
        assert not has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))

    def test_unavailable_host_refuses_without_receipt(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits") as track,
        ):
            provider.return_value.get_code_host_for_url.return_value = None
            with pytest.raises(NitLaneError, match="NIT pull request host is unavailable"):
                publish_nits(ticket, _PR_URL, _HEAD, (_POINT,))
        track.assert_not_called()
        assert not has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))

    def test_mismatched_receipt_refuses_stamp(self) -> None:
        for receipt in (
            NitReceipt(("thread-1",), "b" * 40),
            NitReceipt((), _HEAD),
        ):
            ticket = Ticket.objects.create(overlay="t3-teatree")
            with (
                patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
                patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
                patch("teatree.core.review.nit_publish.track_nits", return_value=receipt),
            ):
                provider.return_value.get_code_host_for_url.return_value = object()
                with pytest.raises(NitLaneError, match="receipt for a different head or point count"):
                    publish_nits(ticket, _PR_URL, _HEAD, (_POINT,))
            assert not has_nit_receipts(ticket, _PR_URL, _HEAD, (_POINT,))

    def test_any_publication_failure_leaves_a_failed_marker_for_the_merge_gate(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=OSError("forge down")),
            pytest.raises(OSError, match="forge down"),
        ):
            publish_nits_with_marker(ticket, _HEAD, (_POINT,), pr_url=_PR_URL)

        assert nit_publication_status(ticket, _HEAD) == "failed"
