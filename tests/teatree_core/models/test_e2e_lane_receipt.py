from django.test import TestCase

from teatree.core.models import E2eMandatoryRun, Ticket
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt


class TestTheReceiptPublication(TestCase):
    def test_a_published_receipt_keeps_its_note_on_repeat_publication(self) -> None:
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.com",
            repo="example/e2e",
            head_sha="a" * 40,
            spec="tests/checkout.spec.ts",
            lane="checkout",
            target="qa",
            result="green",
        )
        note = "https://gitlab.com/example/e2e/-/merge_requests/1#note_42"
        other = "https://gitlab.com/example/e2e/-/merge_requests/2#note_43"
        assert receipt.remember_publication(note)
        assert receipt.remember_publication(note)
        assert not receipt.remember_publication(other)

        receipt.refresh_from_db()
        assert receipt.posted_url == note

    def test_the_run_and_gate_agree_on_the_receipts_published_note(self) -> None:
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.com",
            repo="example/e2e",
            head_sha="a" * 40,
            spec="tests/checkout.spec.ts",
            lane="checkout",
            target="qa",
            result="green",
            posted_url="https://gitlab.com/example/e2e/-/merge_requests/1#note_42",
        )
        ticket = Ticket.objects.create()
        run = E2eMandatoryRun.objects.create(
            ticket=ticket,
            head_sha=receipt.head_sha,
            spec=receipt.spec,
            lane=receipt.lane,
            target=receipt.target,
            result=receipt.result,
            receipt=receipt,
            posted_url="https://gitlab.com/example/e2e/-/merge_requests/1#note_43",
        )
        assert not run.evidence_published
        assert not E2eMandatoryRun.has_green_evidence(ticket, receipt.head_sha)

        run.posted_url = receipt.posted_url
        run.save(update_fields=["posted_url"])
        assert run.evidence_published
        assert E2eMandatoryRun.has_green_evidence(ticket, receipt.head_sha)
