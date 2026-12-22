"""SHA-bound, POSTED E2E evidence artifact for the mandatory-E2E gate.

``E2eMandatoryRun`` is the durable record that a green E2E run happened at a
specific reviewed tree AND was posted. The gate reads it by ``(ticket, head_sha,
result, posted_url≠"")`` so a green run only satisfies the gate at the SHA it was
recorded against and only when its evidence was posted (a recorded-but-unposted
run does not satisfy it). Re-recording the same (ticket, head_sha, spec) is an
update, not a duplicate (idempotent).
"""

import pytest
from django.test import TestCase

from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.models import E2eMandatoryRun, Ticket
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence

_SHA = "c" * 40
_OTHER_SHA = "d" * 40
_URL = "https://example.com/issues/1#note_99"


class TestRecordRun(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/10")

    def test_record_green_posted_run(self) -> None:
        run = E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_SHA,
            spec="e2e/widget.spec.ts",
            evidence=E2eRunEvidence(result="green", posted_url=_URL, target="stack"),
        )
        assert run.pk is not None
        assert run.result == "green"
        assert run.head_sha == _SHA
        assert run.posted_url == _URL
        assert run.target == "stack"

    def test_pre_existing_run_has_unknown_target(self) -> None:
        run = E2eMandatoryRun.objects.create(
            ticket=self.ticket,
            head_sha=_SHA,
            spec="e2e/widget.spec.ts",
            result="green",
            posted_url=_URL,
        )

        assert run.target == "unknown"
        assert "target=unknown" in str(run)

    def test_record_normalizes_sha(self) -> None:
        run = E2eMandatoryRun.record(ticket=self.ticket, head_sha="C" * 40, spec="x", result="green", posted_url=_URL)
        assert run.head_sha == "c" * 40

    def test_re_record_same_spec_and_sha_is_update_not_duplicate(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="green")
        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="green", posted_url=_URL
        )
        rows = E2eMandatoryRun.objects.filter(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts")
        assert rows.count() == 1
        assert rows.first().result == "green"
        assert rows.first().posted_url == _URL

    def test_a_green_run_never_replaces_a_red_one_at_the_same_tree(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="red")

        with pytest.raises(ValueError, match=r"red run of e2e/widget\.spec\.ts"):
            E2eMandatoryRun.record(
                ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="green", posted_url=_URL
            )

        row = E2eMandatoryRun.objects.get(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts")
        assert row.result == "red"
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_a_green_run_is_recorded_at_the_tree_that_fixed_the_red_one(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="red")

        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=_OTHER_SHA, spec="e2e/widget.spec.ts", result="green", posted_url=_URL
        )

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _OTHER_SHA) is True
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_a_red_run_replaces_a_green_one_at_the_same_tree(self) -> None:
        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="green", posted_url=_URL
        )

        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts", result="red")

        rows = E2eMandatoryRun.objects.filter(ticket=self.ticket, head_sha=_SHA, spec="e2e/widget.spec.ts")
        assert [row.result for row in rows] == ["red"]

    def test_a_result_that_is_neither_green_nor_red_is_refused(self) -> None:
        for result in ("passed", "", "greenish"):
            with self.subTest(result=result), pytest.raises(ValueError, match="Unknown E2E result"):
                E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result=result, posted_url=_URL)

        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()


class TestHasGreenEvidence(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/11")

    def test_green_posted_evidence_at_sha(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url=_URL)
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True

    def test_green_but_unposted_is_not_evidence(self) -> None:
        # Recorded-but-unposted: green, but no posted comment URL -> the gate
        # is NOT satisfied (evidence must be posted, not just recorded).
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url="")
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_green_with_a_test_plan_path_is_not_evidence(self) -> None:
        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url="test-plans/example-factory-701.md"
        )
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_green_with_a_link_that_is_no_note_is_not_evidence(self) -> None:
        E2eMandatoryRun.record(
            ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url="https://example.com/issues/1"
        )
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_a_comment_counts_only_at_the_address_its_own_forge_serves_it_at(self) -> None:
        pull = "https://github.com/acme/shop/pull/7"
        for sha, link, counts in ((_SHA, f"{pull}#note_5", False), (_OTHER_SHA, f"{pull}#issuecomment-5", True)):
            E2eMandatoryRun.record(ticket=self.ticket, head_sha=sha, spec="x", result="green", posted_url=link)
            assert E2eMandatoryRun.has_green_evidence(self.ticket, sha) is counts

    def test_no_green_evidence_at_other_sha(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url=_URL)
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _OTHER_SHA) is False

    def test_red_run_is_not_evidence(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="red", posted_url=_URL)
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_no_run_is_not_evidence(self) -> None:
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False


class TestHasVisualVerification(TestCase):
    """The per-ticket (any-SHA) attestation the snapshot-baseline gate reads."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/12")

    def test_green_posted_run_at_any_sha_is_attestation(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_OTHER_SHA, spec="x", result="green", posted_url=_URL)
        assert E2eMandatoryRun.has_visual_verification(self.ticket) is True

    def test_green_but_unposted_is_not_attestation(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url="")
        assert E2eMandatoryRun.has_visual_verification(self.ticket) is False

    def test_red_run_is_not_attestation(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="red", posted_url=_URL)
        assert E2eMandatoryRun.has_visual_verification(self.ticket) is False

    def test_no_run_is_not_attestation(self) -> None:
        assert E2eMandatoryRun.has_visual_verification(self.ticket) is False

    def test_another_tickets_attestation_does_not_carry(self) -> None:
        other = Ticket.objects.create(issue_url="https://example.com/i/13")
        E2eMandatoryRun.record(ticket=other, head_sha=_SHA, spec="x", result="green", posted_url=_URL)
        assert E2eMandatoryRun.has_visual_verification(self.ticket) is False


_SPEC = "e2e/playwright/web/tests/smoke/tooltip.spec.ts"
_TENANTA_DEV = SpecLeg(_SPEC, "tenanta", frozenset({"dev"}))
_ANY_TENANT = SpecLeg(_SPEC, "", frozenset({"dev", "qa"}))


class TestRunLegs(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/14")

    def record(
        self, *, tenant: str = "", target: str = "dev", result: str = "green", head: str = _SHA
    ) -> E2eMandatoryRun:
        evidence = E2eRunEvidence(result=result, posted_url=_URL, target=target, tenant=tenant)
        return E2eMandatoryRun.record_evidence(ticket=self.ticket, head_sha=head, spec=_SPEC, evidence=evidence)

    def test_the_tenant_is_stored_lowercased(self) -> None:
        assert self.record(tenant=" Tenanta ").tenant == "tenanta"

    def test_recording_the_same_leg_again_updates_its_row(self) -> None:
        self.record(tenant="tenanta", result="green")
        self.record(tenant="tenanta", result="red")

        assert [run.result for run in E2eMandatoryRun.objects.filter(ticket=self.ticket)] == ["red"]

    def test_two_tenants_at_one_head_are_two_rows(self) -> None:
        self.record(tenant="tenanta")
        self.record(tenant="tenantd")

        assert E2eMandatoryRun.objects.filter(ticket=self.ticket).count() == 2

    def test_a_run_of_another_tenant_does_not_cover_a_tenant_leg(self) -> None:
        self.record(tenant="tenantd")

        assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])
        assert E2eMandatoryRun.uncovered_legs(self.ticket, _SHA, [_TENANTA_DEV]) == (_TENANTA_DEV,)

    def test_a_run_on_another_environment_does_not_cover_a_leg(self) -> None:
        self.record(tenant="tenanta", target="qa")

        assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])

    def test_a_run_of_the_leg_covers_it(self) -> None:
        self.record(tenant="tenanta")

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])
        assert E2eMandatoryRun.uncovered_legs(self.ticket, _SHA, [_TENANTA_DEV]) == ()

    def test_a_run_with_no_tenant_covers_an_any_tenant_leg_and_no_tenant_leg(self) -> None:
        self.record(tenant="", target="qa")

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_ANY_TENANT])
        assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])

    def test_a_red_run_stays_for_its_own_leg_and_blocks_no_other(self) -> None:
        self.record(tenant="tenanta", result="red")

        self.record(tenant="tenantd", result="green")
        with pytest.raises(ValueError, match="red run"):
            self.record(tenant="tenanta", result="green")

    def test_a_green_run_on_another_environment_does_not_satisfy_a_leg_a_red_run_serves(self) -> None:
        self.record(target="dev", result="red")
        self.record(target="qa", result="green")

        assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_ANY_TENANT])
        assert E2eMandatoryRun.uncovered_legs(self.ticket, _SHA, [_ANY_TENANT]) == (_ANY_TENANT,)

    def test_a_red_run_naming_no_tenant_or_no_target_keeps_every_leg_it_could_be_unserved(self) -> None:
        self.record(tenant="tenanta", target="dev", result="green")

        for tenant, target in (("", "dev"), ("tenanta", "unknown")):
            with self.subTest(tenant=tenant, target=target):
                run = self.record(tenant=tenant, target=target, result="red")

                assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])
                run.delete()

    def test_a_red_run_of_another_tenant_leaves_a_tenant_leg_satisfied(self) -> None:
        self.record(tenant="tenantd", result="red")
        self.record(tenant="tenanta", result="green")

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[_TENANTA_DEV])
