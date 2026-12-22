"""The held-file-name rule and the merge chain under an owner grant."""

from types import SimpleNamespace

import pytest

from teatree.core.merge.authorization import _assert_clear_authorized, _assert_substrate_authorized
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.execution import assert_ci_not_failed
from teatree.core.merge.post_hook import MergeAuditStamps, record_merge_and_advance
from teatree.core.models import MergeAudit, MergeClear, OwnerGrant, OwnerGrantUse
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from teatree.core.models.ticket import Ticket
from tests._merge_chain_fixtures import planned_ticket
from tests._owner_grant_kit import SLACK_SOURCE

pytestmark = pytest.mark.django_db


SLUG = "example-group/tooling/example-factory"
SHA = "a" * 40
PR_ID = 47


def _clear(ticket: Ticket, *paths: str, indeterminate: bool = False) -> MergeClear:
    clear = MergeClear.objects.create(
        ticket=ticket,
        slug=SLUG,
        pr_id=PR_ID,
        reviewed_sha=SHA,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    clear.touched_paths = paths
    clear.substrate_paths_indeterminate = indeterminate
    return clear


def _grant_for(ticket: Ticket, *, gates: tuple[str, ...] = ("held_file",), found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="merge it, AGENTS.md included",
        source=SLACK_SOURCE,
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=gates, subject=ticket.issue_url),
        witness=GrantWitness(quote_found=found),
    )


def _held(clear: MergeClear) -> bool:
    try:
        _assert_substrate_authorized(clear, slug=SLUG, pr_id=PR_ID, human="")
    except MergePreconditionError:
        return True
    return False


class TestTheHeldFileNameRule:
    def test_a_merge_request_touching_agents_md_is_held_without_a_grant(self) -> None:
        assert _held(_clear(planned_ticket(), "AGENTS.md", "docs/a.md")) is True

    def test_a_covering_grant_lifts_the_hold_and_the_merge_audit_names_it(self) -> None:
        ticket = planned_ticket()
        grant = _grant_for(ticket)
        clear = _clear(ticket, "AGENTS.md")

        held = _held(clear)
        record_merge_and_advance(
            clear=clear,
            merged_sha=SHA,
            required_checks_status="green",
            repo_slug=SLUG,
            authorizers=MergeAuditStamps(forge_account="factory-bot"),
        )

        audit = MergeAudit.objects.get()
        use = OwnerGrantUse.objects.get()
        assert (held, audit.owner_grant_id, use.grant_id, use.gate, use.verified) == (
            False,
            grant.pk,
            grant.pk,
            "held_file",
            True,
        )  # ty: ignore[unresolved-attribute]

    def test_a_grant_for_another_ticket_does_not_lift_it(self) -> None:
        _grant_for(planned_ticket())

        assert _held(_clear(planned_ticket(), "AGENTS.md")) is True

    @pytest.mark.parametrize(
        ("paths", "indeterminate"),
        [
            pytest.param(("AGENTS.md", "hooks/scripts/gate_escape.py"), False, id="a-governance-path-beside-it"),
            pytest.param(("AGENTS.md",), True, id="a-diff-the-forge-could-not-be-read-to-the-end"),
        ],
    )
    def test_a_grant_never_lifts_a_hold_the_file_name_did_not_cause(
        self, paths: tuple[str, ...], *, indeterminate: bool
    ) -> None:
        ticket = planned_ticket()
        _grant_for(ticket, gates=("*",))

        assert _held(_clear(ticket, *paths, indeterminate=indeterminate)) is True


class TestARedCheckIsNotPassedByAnyGrant:
    def test_the_chain_with_a_failing_required_check_and_a_grant_in_scope_still_refuses(self) -> None:
        ticket = planned_ticket()
        _grant_for(ticket, gates=("*",))
        clear = _clear(ticket, "AGENTS.md")
        query = SimpleNamespace(ref=SimpleNamespace(slug=SLUG, pr_id=PR_ID), required_checks_status=lambda: "failed")

        _assert_clear_authorized(clear=clear, executing_loop_identity="factory-loop", slug=SLUG, pr_id=PR_ID)
        with pytest.raises(MergePreconditionError, match="refusing bound merge"):
            assert_ci_not_failed(query)  # ty: ignore[invalid-argument-type]
