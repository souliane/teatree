"""A merge that LANDED is not head drift.

Observed live: the keystone merged a PR, then reported ``merged: False`` and
re-escalated because the head readback came back ``(unresolved)``. The read can
come back empty for several reasons (transient forge error,
missing credential, rate limit) — A forge may keep answering for a
merged PR even after its source branch is deleted, so branch deletion is not
established as the cause. Whatever emptied it, the keystone diagnosed the empty
read as drift, named a force-push that never happened, skipped
``record_merge_and_advance``, and left the ticket ``tested`` against a merged PR.

These tests pin the ordering the fix establishes: "did it land?" is settled
BEFORE the read is diagnosed as drift, at both sites that raise on a head they
could not read (the slug reconciliation and §17.4.3 step 2). Everything
that must NOT move is pinned alongside — a head that resolves to a DIFFERENT SHA
is still genuine drift, an unreadable head on an unmerged PR still fails closed,
and the reconcile issues no merge RPC (the forge would 405 a second merge).

Only the GitLab HTTP client (the network boundary) is stubbed; the candidate
enumeration, reconciliation, preconditions, post hook and FSM are real teatree
code. Repo names are neutral placeholders — core/tests stay overlay-agnostic
(BLUEPRINT § 1).
"""

from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest
from django.test import TestCase

from teatree.core.merge import MergePreconditionError, assert_merge_preconditions, merge_ticket_pr, pr_slug_resolution
from teatree.core.models import MergeAudit, MergeClear, Session, Ticket
from teatree.utils.pr_ref import PrRef
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test
from tests.teatree_core.test_merge_execution import _merge_calls

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_REVIEWED_SHA = "a" * 40
_DRIFTED_SHA = "b" * 40
_MERGE_COMMIT = "c" * 40
_PR_ID = 4142

_SLUG = "example-org/example-repo"
_CANDIDATE = "downstream-org/downstream-overlay"


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The provenance gate has its own suite; these tests assert the
    # landed-vs-drift ordering and would otherwise fail closed on a stub author.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _forge(*, head: str = "", state: str = "merged", merge_commit: str = _MERGE_COMMIT) -> GitLabApiStub:
    return GitLabApiStub(sha=head, state=state, merge_commit_sha=merge_commit)


class _OnlyTheCandidateAnswers(GitLabApiStub):
    def get_json(self, endpoint: str) -> object:
        if quote(_CANDIDATE, safe="") in endpoint:
            return {"iid": _PR_ID, "sha": _DRIFTED_SHA, "state": "opened"}
        if "/merge_requests/" in endpoint:
            self.calls.append(endpoint)
            message = "404 Not Found"
            raise httpx.HTTPStatusError(
                message,
                request=httpx.Request("GET", f"https://gitlab.example/{endpoint}"),
                response=httpx.Response(httpx.codes.NOT_FOUND),
            )
        return super().get_json(endpoint)


def _clear(ticket: Ticket | None = None) -> MergeClear:
    # The rubric done-gate runs at this chokepoint; the real path has an independent
    # verifier grade the rubric, so the audited bypass stands in (cf. _seed_sibling_verdict).
    if ticket is not None:
        waive_rubric(ticket)
        record_merge_prerequisites_for_test(ticket, _REVIEWED_SHA)
    from teatree.core.models.review_verdict import ReviewVerdict

    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=_PR_ID,
        slug=_SLUG,
        reviewed_sha=_REVIEWED_SHA,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.DOCS,
        host_kind="gitlab",
    )
    # What the real `ticket clear` keystone records; the verdict gate needs it.
    ReviewVerdict.record(
        pr_id=clear.pr_id,
        slug=clear.slug,
        reviewed_sha=clear.reviewed_sha,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity=clear.reviewer_identity,
        blast_class=clear.blast_class,
        gh_verify_result=clear.gh_verify_result,
        ticket=clear.ticket,
    )
    return clear


def _ref() -> PrRef:
    return PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="gitlab")


def _reconcile_slug(*, candidates: list[str] | None = None) -> str:
    with patch(
        "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs",
        return_value=[_SLUG] if candidates is None else candidates,
    ):
        return pr_slug_resolution._reconcile_slug_against_reviewed_sha(
            initial_slug=_SLUG,
            pr_id=_PR_ID,
            reviewed_sha=_REVIEWED_SHA,
            host_kind="gitlab",
        )


class TestLandedMergeIsReconciledNotEscalated(TestCase):
    """The reported shape: the merge succeeded, the head readback returned nothing."""

    def test_slug_reconciliation_keeps_the_initial_repo(self) -> None:
        with patch_gitlab(_forge()):
            assert _reconcile_slug() == _SLUG

    def test_step_two_returns_a_reconcile_instead_of_refusing(self) -> None:
        clear = _clear(Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED))

        with patch_gitlab(_forge()):
            precheck = assert_merge_preconditions(
                clear=clear,
                executing_loop_identity="merge-loop",
                ref=_ref(),
            )

        assert precheck.needs_reconcile
        assert precheck.already_merged_sha == _MERGE_COMMIT

    def test_keystone_reports_merged_and_advances_the_fsm(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        with (
            patch_gitlab(_forge()),
            patch("teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs", return_value=[_SLUG]),
        ):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert outcome.merged_sha == _MERGE_COMMIT
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).exists()
        session = Session.objects.filter(ticket=ticket).first()
        assert session is not None
        assert "merged" in session.visited_phases

    def test_keystone_issues_no_second_merge_rpc(self) -> None:
        """The forge would 405 a second merge — the reconcile records, never re-merges."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        forge = _forge()

        with (
            patch_gitlab(forge),
            patch("teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs", return_value=[_SLUG]),
        ):
            merge_ticket_pr(clear=_clear(ticket), executing_loop_identity="merge-loop")

        assert _merge_calls(forge) == []


class TestOnlyALandedMergeTakesTheReconcilePath(TestCase):
    """Everything that must stay fail-closed while the landed case is recovered."""

    def test_unreadable_head_on_an_open_pr_is_still_refused(self) -> None:
        with (
            patch_gitlab(_forge(state="opened", merge_commit="")),
            pytest.raises(MergePreconditionError),
        ):
            _reconcile_slug()

    def test_a_merged_pr_the_forge_names_no_commit_for_is_still_refused(self) -> None:
        """A degraded payload is a non-answer too — it must not unlock the reconcile."""
        with (
            patch_gitlab(_forge(merge_commit="")),
            pytest.raises(MergePreconditionError),
        ):
            _reconcile_slug()

    def test_a_head_that_resolves_to_a_different_sha_stays_genuine_drift(self) -> None:
        with (
            patch_gitlab(_forge(head=_DRIFTED_SHA)),
            pytest.raises(MergePreconditionError) as exc,
        ):
            _reconcile_slug()

        assert "PR head moved" in str(exc.value)

    def test_step_two_still_refuses_an_unreadable_head_on_an_open_pr(self) -> None:
        clear = _clear(Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED))

        with (
            patch_gitlab(_forge(state="opened", merge_commit="")),
            pytest.raises(MergePreconditionError) as exc,
        ):
            assert_merge_preconditions(clear=clear, executing_loop_identity="merge-loop", ref=_ref())

        clear.refresh_from_db()
        assert clear.consumed_at is None
        assert "could not resolve the live head SHA" in str(exc.value)


class TestUnreadableHeadNeverNamesAForcePush(TestCase):
    """Acceptance 2: "could not resolve" and "resolved to a different SHA" read differently."""

    def test_unreadable_initial_head_with_a_readable_candidate_is_not_called_drift(self) -> None:
        with (
            patch_gitlab(_OnlyTheCandidateAnswers()),
            pytest.raises(MergePreconditionError) as exc,
        ):
            _reconcile_slug(candidates=[_SLUG, _CANDIDATE])

        message = str(exc.value)
        assert "PR head moved" not in message, f"an unreadable head is not a moved head; got: {message}"
        assert "force-push" not in message
        assert "could not read the live head" in message
        assert _CANDIDATE in message
