"""The REVIEW_REQUESTED → MERGED keystone transition (BLUEPRINT §17.4).

These tests exercise the missing FSM transition, its §17.4.3 pre-condition
hook, the ``expected_head_oid`` SHA-binding (TOCTOU/replay defence), and the
atomic post hook (CLEAR-consume + audit + attestation + ``mark_merged()``).
Only the unstoppable external — the GitLab HTTP client — is stubbed; every
teatree model / FSM / DB write is real.
"""

import itertools
import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from teatree.core.backend_protocols import ForgeMergeResult, PrMergeState
from teatree.core.merge import (
    MergeHeadMovedError,
    MergeOutcome,
    MergePreconditionError,
    MergeReplayError,
    MergeTransientError,
    assert_merge_preconditions,
    ci_rollup,
    execute_bound_merge,
    merge_response,
    merge_ticket_pr,
    record_merge_and_advance,
)
from teatree.core.merge.bound_token import bound_merge_delegate
from teatree.core.models import ClearRequest, MergeAudit, MergeClear, PullRequest, Session, Ticket, Worktree
from teatree.deploy_layout import ENTRYPOINT
from teatree.utils.pr_ref import PrRef
from tests._db_failure import database_failure
from tests._dispatched_verdicts import dispatched_review_task
from tests._expedite_kit import due_today
from tests._gitlab_merge_stub import (
    MR_DESCRIPTION,
    FailingGitLabClient,
    GitLabApiStub,
    UnreadablePipelinesGitLabClient,
    gitlab_response,
    patch_gitlab,
)
from tests._owner_aliases import register_owner_aliases
from tests._scoped_sleep import sleep_recorded
from tests.factories import waive_rubric
from tests.teatree_core.conftest import (
    IMMEDIATE_BACKEND,
    CommandOverlay,
    record_merge_prerequisites_for_test,
    record_owned_pr_for_test,
)
from tests.teatree_core.merge.partial_merge_helpers import PrBodiesClient

_GIT = shutil.which("git") or "git"

_MOCK_OVERLAY = {"t3-teatree": CommandOverlay()}

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The public-repo author gate is exercised by
    # ``test_merge_execution_author_gate``; these §17.4.3 mechanics tests
    # pre-date it and assert other failure modes, so the gate is a no-op here.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


_SHA = "a" * 40
_MOVED = "b" * 40
_HEAD_MOVED = {
    "merge_status": httpx.codes.CONFLICT,
    "merge_body": json.dumps({"message": "SHA does not match HEAD of source branch"}),
}
_MERGE_COMMIT_PROJECT = {"merge_method": "merge"}
_POLICY_REFUSAL = {
    "merge_status": httpx.codes.UNPROCESSABLE_ENTITY,
    "merge_body": json.dumps({"message": "Branch cannot be merged"}),
}


def _clear(ticket: Ticket, **overrides: object) -> MergeClear:
    # The rubric done-gate runs at this chokepoint; the real path has an independent
    # verifier grade the rubric, so the audited bypass stands in (cf. _seed_sibling_verdict).
    waive_rubric(ticket)
    defaults: dict[str, object] = {
        "ticket": ticket,
        "pr_id": 859,
        "slug": "souliane/teatree",
        "reviewed_sha": _SHA,
        "reviewer_identity": "cold-reviewer",
        "gh_verify_result": MergeClear.VerifyResult.GREEN,
        "blast_class": MergeClear.BlastClass.DOCS,
        "host_kind": "gitlab",
    }
    defaults.update(overrides)
    clear = MergeClear.objects.create(**defaults)
    record_merge_prerequisites_for_test(ticket, clear.reviewed_sha)
    _seed_sibling_verdict(clear)
    return clear


def _seed_sibling_verdict(clear: MergeClear) -> None:
    """Record the MERGE_SAFE ``ReviewVerdict`` the real ``ticket clear`` keystone records.

    These tests build the CLEAR via ``.objects.create()`` (bypassing the
    ``ticket clear`` command that records the sibling verdict), so they must
    seed it themselves or the review-verdict gate in
    ``execute_bound_merge`` fails closed. Seeding the verdict is NOT a weakening
    — it reproduces exactly what the production ``clear`` path records (a
    non-author ``merge_safe`` at the reviewed SHA). Skipped when the CLEAR's
    reviewer is not an independent checker, or its checks are non-green: those CLEARs
    are refused at the authorization step BEFORE the gate, and
    ``ReviewVerdict.record`` would itself reject them.
    """
    from teatree.core.models.review_verdict import ReviewVerdict
    from teatree.core.models.reviewer_identity import is_independent_reviewer_identity

    if (
        not is_independent_reviewer_identity(clear.reviewer_identity)
        or clear.gh_verify_result != MergeClear.VerifyResult.GREEN
    ):
        return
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


def _record_merge_safe_verdict(*, pr_id: int, sha: str, slug: str = "souliane/teatree") -> None:
    """Record a non-author MERGE_SAFE verdict at *sha* for a direct ``execute_bound_merge`` call."""
    from teatree.core.models.review_verdict import ReviewVerdict

    owner = PullRequest.objects.filter(repo=slug, iid=str(pr_id)).select_related("ticket").first()
    if owner is None:
        record_owned_pr_for_test(slug=slug, pr_id=pr_id, head_sha=sha)
    else:
        record_merge_prerequisites_for_test(owner.ticket, sha)
    ReviewVerdict.record(
        pr_id=pr_id,
        slug=slug,
        reviewed_sha=sha,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="cold-reviewer",
        task=dispatched_review_task(slug=slug, pr_id=pr_id, sha=sha),
    )


def _run(clear: MergeClear, stub: GitLabApiStub, identity: str = "merge-loop") -> MergeOutcome:
    with patch_gitlab(stub):
        return merge_ticket_pr(clear=clear, executing_loop_identity=identity)


def _merge_calls(stub: GitLabApiStub) -> list[str]:
    return [call for call in stub.calls if call.endswith("/merge")]


class TestMergeKeystoneHappyPath(TestCase):
    def test_merge_advances_fsm_and_writes_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        outcome = _run(clear, GitLabApiStub())

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.required_checks_status == "green"
        session = Session.objects.filter(ticket=ticket).first()
        assert session is not None
        assert "merged" in session.visited_phases

    def test_the_session_the_merge_is_recorded_on_is_not_left_open(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)

        _run(_clear(ticket), GitLabApiStub())

        recorded = [session for session in Session.objects.filter(ticket=ticket) if "merged" in session.visited_phases]
        assert [session.ended_at is not None for session in recorded] == [True]

    def test_expected_head_oid_is_bound_to_verified_sha(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub()
        _run(clear, stub)
        assert [payload["sha"] for payload in stub.merge_payloads] == [_SHA]


class TestMergeKeystonePreconditions(TestCase):
    def test_logic_clear_touching_a_workflow_requires_named_signoff(self) -> None:
        self._assert_execution_path_requires_signoff(".github/workflows/ci.yml")

    def test_logic_clear_touching_deploy_requires_named_signoff(self) -> None:
        self._assert_execution_path_requires_signoff(ENTRYPOINT)

    def _assert_execution_path_requires_signoff(self, path: str) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, blast_class=MergeClear.BlastClass.LOGIC)
        stub = GitLabApiStub()
        with (
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=[path]),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _run(clear, stub)

        clear.refresh_from_db()
        ticket.refresh_from_db()
        assert clear.consumed_at is None
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert not stub.merge_payloads
        assert not MergeAudit.objects.filter(clear=clear).exists()

    def test_substrate_blast_class_is_never_auto_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, blast_class=MergeClear.BlastClass.SUBSTRATE)
        with pytest.raises(MergePreconditionError, match="substrate"):
            _run(clear, GitLabApiStub())
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_self_issued_clear_is_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, reviewer_identity="merge-loop")
        with pytest.raises(MergePreconditionError, match="independent"):
            _run(clear, GitLabApiStub(), identity="merge-loop")

    def test_non_reviewer_role_clear_is_refused_at_merge_time(self) -> None:
        # ``MergeClear.issue()`` rejects a
        # maker/coding-agent/loop reviewer_identity at issue time, but a row
        # written directly via ``.objects.create()`` (fixture, migration,
        # ORM bypass) skips that guard. ``_assert_clear_authorized`` must
        # therefore re-check the same role classification at merge time —
        # an equality check against the executing loop alone is not enough.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, reviewer_identity="coding-agent")
        with pytest.raises(MergePreconditionError, match=r"non-reviewer role|independent cold reviewer"):
            _run(clear, GitLabApiStub(), identity="merge-loop")
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None

    def test_every_non_reviewer_role_prefix_is_refused_at_merge_time(self) -> None:
        # Every prefix in ``NON_REVIEWER_AGENT_PREFIXES`` (the shared role
        # list at ``merge_clear.py``) must be rejected. The merge-time
        # guard reads the same helper as the issue-time guard so the two
        # gates cannot drift apart (§17.8 clause 3).
        non_reviewer_identities = [
            "maker:agent-7",
            "maker-bot-3",
            "coding-agent",
            "coding-agent-9",
            "coding",
            "loop",
            "loop-merge",
        ]
        for identity in non_reviewer_identities:
            ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
            clear = _clear(ticket, reviewer_identity=identity)
            with pytest.raises(MergePreconditionError, match=r"non-reviewer role|independent cold reviewer"):
                _run(clear, GitLabApiStub(), identity="merge-loop")
            clear.refresh_from_db()
            assert clear.consumed_at is None, f"non-reviewer {identity!r} must not consume the CLEAR"

    def test_human_authorized_on_non_substrate_clear_is_refused(self) -> None:
        # The recorded-human-approval path is substrate-only — presenting
        # --human-authorized against a logic/docs CLEAR is refused so it
        # can never bypass independent loop review (invariant 8).
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, blast_class=MergeClear.BlastClass.LOGIC)
        stub = GitLabApiStub()
        with (
            patch_gitlab(stub),
            pytest.raises(MergePreconditionError, match="substrate-only"),
        ):
            merge_ticket_pr(
                clear=clear,
                executing_loop_identity="merge-loop",
                human_authorized="owner-123",
            )
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_stale_sha_is_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with pytest.raises(MergePreconditionError, match="head moved"):
            _run(clear, GitLabApiStub(sha=_MOVED))
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_sha_bind_precondition_runs_the_named_registry_gate(self) -> None:
        # The named ``sha_bind`` gate (``merge.sha_bind.verify_sha_bound``) IS the
        # enforcing code in the precondition path — not a dead registry entry beside
        # an inline ``!=`` twin. Force the gate to report "not bound" while the live
        # head equals the reviewed SHA: the merge is refused, so the gate's verdict —
        # not a parallel copy — drives the SHA-bind check.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with (
            patch("teatree.core.merge.execution.verify_sha_bound", return_value=False) as gate,
            pytest.raises(MergePreconditionError, match="head moved"),
        ):
            _run(clear, GitLabApiStub())  # head == reviewed_sha — the inline twin would PASS
        gate.assert_called_once_with(cleared_sha=_SHA, live_sha=_SHA)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_expedite_flag_does_not_bypass_sha_bind(self) -> None:
        # A due date grants NO merge bypass. An expedited ticket whose head
        # moved off the reviewed SHA is refused exactly like a non-expedited one.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, extra=due_today())
        clear = _clear(ticket)
        with pytest.raises(MergePreconditionError, match="head moved"):
            _run(clear, GitLabApiStub(sha=_MOVED))
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_draft_pr_is_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with pytest.raises(MergePreconditionError, match="draft"):
            _run(clear, GitLabApiStub(draft=True))

    def test_non_green_required_check_refused(self) -> None:
        # A branch-protection-REQUIRED context that concluded FAILURE refuses the merge.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with pytest.raises(MergePreconditionError, match="not green"):
            _run(clear, GitLabApiStub(pipeline_status="failed"))

    def test_consumed_clear_not_actionable(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        clear.consumed_at = timezone.now()
        clear.save(update_fields=["consumed_at"])
        with pytest.raises(MergePreconditionError, match="not actionable"):
            _run(clear, GitLabApiStub())

    def test_head_moved_during_merge_is_fail_closed(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with pytest.raises(MergeHeadMovedError):
            _run(clear, GitLabApiStub(**_HEAD_MOVED))
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert not (MergeAudit.objects.filter(clear=clear).exists())


class TestMergeClearActionable(TestCase):
    def test_missing_field_is_treated_as_absent(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        assert not (_clear(ticket, reviewer_identity="").is_actionable())

    def test_fully_populated_unconsumed_is_actionable(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        assert _clear(ticket).is_actionable()

    def test_str_renders_slug_pr_and_sha(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        assert "souliane/teatree#859" in str(clear)
        audit = MergeAudit.objects.create(clear=clear, merged_sha="d" * 40, required_checks_status="green")
        assert "souliane/teatree#859" in str(audit)


class TestMergeExecutionEdgeCases(TestCase):
    def test_unreadable_merge_account_refuses_before_the_forge_write(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, actor_kind=MergeClear.ActorKind.FACTORY_LOOP)
        stub = GitLabApiStub()

        with (
            patch(
                "teatree.backends.gitlab.client.GitLabCodeHost.current_user", side_effect=RuntimeError("forge offline")
            ),
            pytest.raises(MergePreconditionError, match="merge forge account could not be verified"),
        ):
            _run(clear, stub)

        assert _merge_calls(stub) == []

    def test_a_merge_a_delegate_makes_records_the_account_it_acts_as_on_the_clear_and_the_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, actor_kind=MergeClear.ActorKind.FACTORY_LOOP)
        delegate = MagicMock(return_value=ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha=_MOVED))

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="worker-bot"),
            bound_merge_delegate(clear.slug, delegate, "the-owner"),
        ):
            outcome = _run(clear, GitLabApiStub())

        clear.refresh_from_db()
        assert outcome.merged_sha == _MOVED
        assert clear.merge_forge_account == "the-owner"
        assert MergeAudit.objects.get(clear=clear).forge_account == "the-owner"

    def test_non_mergeclear_input_is_refused(self) -> None:
        with pytest.raises(MergePreconditionError, match="requires a MergeClear"):
            merge_ticket_pr(clear=object(), executing_loop_identity="merge-loop")

    def test_missing_live_head_sha_is_refused(self) -> None:
        """An unreadable head is refused as unreadable, never reported as moved."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        with (
            patch_gitlab(FailingGitLabClient()),
            pytest.raises(MergePreconditionError, match="could not read the live head") as exc,
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert "PR head moved" not in str(exc.value)

    def test_generic_merge_failure_is_refused_not_head_moved(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        with pytest.raises(MergePreconditionError, match="failed"):
            _run(clear, GitLabApiStub(**_POLICY_REFUSAL))

    def test_a_running_pipeline_is_not_green(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        with pytest.raises(MergePreconditionError, match="not green"):
            _run(clear, GitLabApiStub(pipeline_status="running"))

    def test_assert_preconditions_rejects_non_mergeclear(self) -> None:
        with pytest.raises(MergePreconditionError, match="no MergeClear row"):
            assert_merge_preconditions(
                clear=object(),
                executing_loop_identity="merge-loop",
                ref=PrRef(slug="souliane/teatree", pr_id=1),
            )

    def test_merge_in_unconfigured_provider_context_fails_loudly(self) -> None:
        # The §9 risk: a merge in a context where the backends app is not
        # registered must RAISE loudly (the fail-safe _UnconfiguredProvider's
        # build_* raise RuntimeError), never silently no-op or shell out.
        from teatree.core import backend_registry

        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        real = backend_registry.get_backend_provider()
        backend_registry.register_backend_provider(backend_registry._UNCONFIGURED)
        try:
            with pytest.raises(RuntimeError, match="no backend provider registered"):
                merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")
        finally:
            backend_registry.register_backend_provider(real)

    def test_pipeline_query_failure_is_not_green(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        with pytest.raises(MergePreconditionError, match="not green"):
            _run(clear, UnreadablePipelinesGitLabClient())

    def test_record_advance_skips_mark_merged_when_state_not_in_review(self) -> None:
        # A clear whose ticket is already past MERGED (e.g. RETRO_RECORDED):
        # the post hook still consumes + audits but does not force a
        # backward FSM move.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.RETRO_RECORDED)
        clear = _clear(ticket)
        outcome = _run(clear, GitLabApiStub())
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.RETRO_RECORDED
        assert outcome.ticket_state == Ticket.State.RETRO_RECORDED
        assert MergeAudit.objects.filter(clear=clear).exists()

    def test_record_advance_promotes_started_ticket_to_merged(self) -> None:
        """PR-merge keystone advances a ``WORK_STARTED`` ticket to ``MERGED``.

        The original guard only fired ``mark_merged()`` when the ticket was
        already at ``REVIEW_REQUESTED``/``MERGED``, so tickets whose PR landed
        while the FSM still read ``WORK_STARTED`` stayed visibly stuck at
        ``work_started`` on the statusline. The post hook must reconcile any
        pre-MERGED non-terminal state to ``MERGED``.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.WORK_STARTED)
        clear = _clear(ticket)
        outcome = _run(clear, GitLabApiStub())
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED, f"PR merged but ticket stuck at {ticket.state}"
        assert outcome.ticket_state == Ticket.State.MERGED
        assert MergeAudit.objects.filter(clear=clear).exists()

    def test_record_advance_promotes_every_pre_merged_state(self) -> None:
        """State-complete: PR-merge keystone advances EVERY pre-merged state to MERGED.

        Pins the contract so a future-added pre-merged state can't silently
        re-introduce the ``stale-started`` class. ``RETRO_RECORDED`` /
        ``DELIVERED`` / ``IGNORED`` stay where they are (covered by sibling
        skip-test).
        """
        pre_merged = [
            Ticket.State.NOT_STARTED,
            Ticket.State.SCOPED,
            Ticket.State.WORK_STARTED,
            Ticket.State.CODED,
            Ticket.State.TESTED,
            Ticket.State.SELF_REVIEWED,
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
        ]
        for idx, start_state in enumerate(pre_merged):
            ticket = Ticket.objects.create(overlay="t3-teatree", state=start_state)
            clear = _clear(ticket, pr_id=2000 + idx)
            outcome = _run(clear, GitLabApiStub())
            ticket.refresh_from_db()
            assert ticket.state == Ticket.State.MERGED, f"PR merged but {start_state} did not advance to MERGED"
            assert outcome.ticket_state == Ticket.State.MERGED

    def test_merge_response_non_json_falls_back_to_expected_head(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        outcome = _run(clear, GitLabApiStub(merge_body="not-json-at-all"))

        assert outcome.merged_sha == _SHA

    def test_ticketless_clear_adopts_the_pr_owner_after_merge(self) -> None:
        owner = record_owned_pr_for_test(slug="souliane/teatree", pr_id=900, head_sha=_SHA)
        clear = MergeClear.objects.create(
            ticket=None,
            pr_id=900,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
            host_kind="gitlab",
        )
        _seed_sibling_verdict(clear)
        outcome = _run(clear, GitLabApiStub())
        assert outcome.ticket_state == Ticket.State.MERGED
        owner.refresh_from_db()
        assert owner.state == Ticket.State.MERGED
        clear.refresh_from_db()
        assert clear.consumed_at is not None


class TestLostPostHookRecoverable(TestCase):
    """A lost post-merge-hook must be RECOVERABLE, not a permanent brick.

    Without reconciliation the retry fails ``live_sha != reviewed_sha`` forever
    (the live head is now the merge commit / the MR is merged) and the loop never
    self-issues a replacement — a permanently stranded "merged-on-the-forge,
    not-in-FSM" ticket. The retry reconciles: it consumes the single-use CLEAR and
    advances the FSM.
    """

    def test_lost_post_hook_then_retry_reconciles_fsm(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(merge_sha="mergecommit0deadbeef")

        boom = RuntimeError("post hook lost (process killed between execute and record)")
        with (
            patch_gitlab(stub),
            patch("teatree.core.merge.execution.record_merge_and_advance", side_effect=boom),
            pytest.raises(RuntimeError, match="post hook lost"),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert stub.merged is True
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None
        assert not MergeAudit.objects.filter(clear=clear).exists()

        with patch_gitlab(stub):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.get(clear=clear).merged_sha == "mergecommit0deadbeef"
        assert len(_merge_calls(stub)) == 1
        assert outcome.merged_sha == "mergecommit0deadbeef"

    def test_reconcile_only_when_merged_at_reviewed_sha(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        with (
            patch_gitlab(GitLabApiStub(sha=_MOVED, state="merged", merge_sha="othermerge0")),
            pytest.raises(MergePreconditionError, match="head moved"),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None

    def test_reconcile_falls_back_to_reviewed_sha_when_no_merge_commit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        outcome = _run(clear, GitLabApiStub(state="merged", merge_commit_sha=""))

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert outcome.merged_sha == _SHA

    def test_reconcile_consumes_clear_exactly_once(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(state="merged")

        _run(clear, stub)
        clear.refresh_from_db()
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).count() == 1

        with pytest.raises(MergePreconditionError, match="not actionable"):
            _run(clear, stub)
        assert MergeAudit.objects.filter(clear=clear).count() == 1

    def test_substrate_clear_is_not_reconciled_without_human_approval(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, blast_class=MergeClear.BlastClass.SUBSTRATE)

        with pytest.raises(MergePreconditionError, match="substrate"):
            _run(clear, GitLabApiStub(state="merged"))
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None

    def test_self_issued_clear_is_not_reconciled(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, reviewer_identity="merge-loop")

        with pytest.raises(MergePreconditionError, match="independent"):
            _run(clear, GitLabApiStub(state="merged"))
        clear.refresh_from_db()
        assert clear.consumed_at is None


class TestFetchPrMergeState(TestCase):
    """`CodeHostQuery.pr_merge_state` fails closed so reconciliation never fires on bad data."""

    def _state(self, client: GitLabApiStub) -> PrMergeState:
        with patch_gitlab(client):
            return ci_rollup.CodeHostQuery.for_ref(PrRef(slug="souliane/teatree", pr_id=1)).pr_merge_state()

    def test_an_unreadable_merge_request_returns_empty_state(self) -> None:
        state = self._state(FailingGitLabClient())
        assert state.state == ""
        assert state.is_merged is False

    def test_malformed_json_returns_empty_state(self) -> None:
        state = self._state(GitLabApiStub(merge_request_override=ValueError("Expecting value")))
        assert state.state == ""

    def test_non_dict_json_returns_empty_state(self) -> None:
        assert self._state(GitLabApiStub(merge_request_override=[1, 2, 3])).state == ""

    def test_merged_without_merge_commit_falls_back_to_the_head(self) -> None:
        state = self._state(GitLabApiStub(state="merged", merge_commit_sha=""))
        assert state.is_merged is True
        assert state.merge_commit_oid == _SHA


class TestConcurrentConsumptionReplayDefence(TestCase):
    """N1 concurrent-consumption replay defence.

    Two executors that both passed the UNLOCKED preconditions must not both
    consume the single-use CLEAR. The post hook re-asserts ``consumed_at is
    None`` under the row lock — exactly one wins.
    """

    def test_double_post_hook_consumes_once_and_second_raises(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        # Executor A reaches the post hook first and wins.
        state_a = record_merge_and_advance(
            clear=clear,
            merged_sha="landeddeadbeef",
            required_checks_status="green",
        )
        assert state_a == Ticket.State.MERGED

        # Executor B passed the same unlocked assert_merge_preconditions
        # (it held a stale in-memory clear) and now reaches the post hook
        # with the row already consumed — it must lose under the lock.
        with pytest.raises(MergeReplayError, match="already consumed"):
            record_merge_and_advance(
                clear=clear,
                merged_sha="landeddeadbeef",
                required_checks_status="green",
            )

        # Exactly one audit, one FSM advance — no double-merge.
        assert MergeAudit.objects.filter(clear=clear).count() == 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED

    def test_full_keystone_twice_same_clear_second_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        first = _run(clear, GitLabApiStub())
        assert first.ticket_state == Ticket.State.MERGED

        with pytest.raises(MergePreconditionError):
            _run(clear, GitLabApiStub())
        assert MergeAudit.objects.filter(clear=clear).count() == 1


class TestSiblingClearSupersedeAndRepoSlugStamp(TestCase):
    """§15 sibling-CLEAR supersede + ``MergeAudit.repo_slug`` stamp in the post hook."""

    def test_post_hook_stamps_the_reconciled_repo_slug_on_the_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        record_merge_and_advance(
            clear=clear,
            merged_sha="landeddeadbeef",
            required_checks_status="green",
            repo_slug="downstream-org/downstream-repo",
        )
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.repo_slug == "downstream-org/downstream-repo"

    def test_merge_supersedes_only_same_pr_sibling_unconsumed_clears(self) -> None:
        # Consuming ONE CLEAR by a merge supersedes every sibling unconsumed
        # CLEAR for the SAME (slug, pr_id) — a head-move re-review's orphaned older
        # CLEAR is consumed in the same atomic block, so it can no longer ratchet
        # S4 stale-RED. A different PR's CLEAR is untouched.
        # A workstream slug resolves its repo from the ticket before the running
        # clone's origin, so the issue_url is what keeps this hermetic in any clone.
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://github.com/souliane/teatree/pull/555",
        )
        older = MergeClear.objects.create(
            ticket=ticket,
            pr_id=555,
            slug="555-feat",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        merged = MergeClear.objects.create(
            ticket=ticket,
            pr_id=555,
            slug="555-feat",
            reviewed_sha="b" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        unrelated = MergeClear.objects.create(
            ticket=ticket,
            pr_id=999,
            slug="999-other",
            reviewed_sha="c" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        record_merge_and_advance(
            clear=merged,
            merged_sha="landeddeadbeef",
            required_checks_status="green",
            repo_slug="souliane/teatree",
        )
        older.refresh_from_db()
        merged.refresh_from_db()
        unrelated.refresh_from_db()
        assert merged.consumed_at is not None, "the merged CLEAR is consumed"
        assert older.consumed_at is not None, "the sibling for the same PR is superseded"
        assert unrelated.consumed_at is None, "a different PR's CLEAR must NOT be superseded"
        # Only the merged CLEAR gets an audit — superseding writes no extra audit.
        assert MergeAudit.objects.count() == 1

    def test_full_keystone_stamps_the_repo_slug_it_merged_against(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        _run(clear, GitLabApiStub())
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.repo_slug == "souliane/teatree"


class _LockOnce:
    """Wraps the real ``select_for_update`` manager call, raising a transient lock once.

    Models: a fix-agent holds a row lock for a moment while the loop's post
    hook opens its ``atomic()`` block, so the first attempt at the post-hook
    write hits a ``lock_timeout`` ``OperationalError``. After the simulated
    holder releases, the real manager call runs and the merge record lands.
    """

    def __init__(self, real_select_for_update: Callable[..., object]) -> None:
        self._real = real_select_for_update
        self.calls = 0

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        if self.calls == 1:
            raise database_failure()
        return self._real(*args, **kwargs)


class TestMergeKeystoneTransientLockResilience(TransactionTestCase):
    """— the post-hook write survives a transient lock.

    The merge keystone is the one path that advances a PR to MERGED. A
    ``lock_timeout`` ``OperationalError`` from a concurrent writer must NOT abort the
    ceremony mid-flight; the bounded retry-on-locked around
    ``record_merge_and_advance``'s atomic write blocks-then-proceeds. The retry runs
    only outside an open transaction, so this case cannot sit inside ``TestCase``'s.
    """

    def test_transient_lock_in_post_hook_is_retried_not_crashed(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        lock_once = _LockOnce(MergeClear.objects.select_for_update)
        with (
            sleep_recorded(),
            patch.object(MergeClear.objects, "select_for_update", side_effect=lock_once),
        ):
            outcome = _run(clear, GitLabApiStub())

        assert lock_once.calls >= 2, "the post-hook write was not retried past the transient lock"
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        # Exactly one audit — the retry re-runs the idempotent post hook, it
        # does not double-merge.
        assert MergeAudit.objects.filter(clear=clear).count() == 1
        assert outcome.ticket_state == Ticket.State.MERGED

    def test_clear_issue_survives_a_transient_lock(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        request = ClearRequest(
            pr_id=4242,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            ticket=ticket,
        )

        real_create = MergeClear.objects.create
        call_count = {"n": 0}

        def _create_lock_once(*args: object, **kwargs: object) -> object:
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise database_failure()
            return real_create(*args, **kwargs)

        with (
            sleep_recorded(),
            patch.object(MergeClear.objects, "create", side_effect=_create_lock_once),
        ):
            clear = MergeClear.issue(request)

        assert call_count["n"] >= 2, "MergeClear.issue did not retry past the transient lock"
        assert clear.pk is not None
        assert MergeClear.objects.filter(pk=clear.pk).count() == 1


class TestIsTransientMergeResponse(TestCase):
    """The pure classifier separating a transient forge response from a refusal."""

    def test_zero_rc_is_never_transient(self) -> None:
        assert merge_response._is_transient_merge_response(0, '{"sha": "x"}', "") is False

    def test_empty_body_failure_is_transient(self) -> None:
        assert merge_response._is_transient_merge_response(1, "", "") is True

    def test_truncated_json_marker_is_transient(self) -> None:
        assert merge_response._is_transient_merge_response(1, "", "unexpected end of JSON input") is True

    def test_5xx_marker_is_transient(self) -> None:
        assert merge_response._is_transient_merge_response(1, "", "503 Service Unavailable") is True

    def test_policy_refusal_is_not_transient(self) -> None:
        assert merge_response._is_transient_merge_response(1, "", "Pull Request is not mergeable (405)") is False

    def test_policy_marker_wins_over_a_transient_token(self) -> None:
        # A refusal mentioning a transient-looking token is still a refusal.
        assert merge_response._is_transient_merge_response(1, "", "422 unprocessable; gateway timeout") is False

    def test_explicit_non_transient_message_is_not_transient(self) -> None:
        assert merge_response._is_transient_merge_response(1, "", "Validation failed: base must be a branch") is False


def _transient_merge_responses(*, fail_times: int | None) -> Iterator[httpx.Response]:
    attempts = itertools.count()
    while fail_times is None or next(attempts) < fail_times:
        yield gitlab_response(httpx.codes.BAD_GATEWAY, "")
    yield gitlab_response(httpx.codes.OK, json.dumps({"merge_commit_sha": "merged0deadbeef"}))


class TestTransientMergeRetry(TestCase):
    """A transient/empty forge merge response is retried, not stranded.

    The retry is guaranteed: a transient response is classified distinctly, retried a
    bounded number of times, and never consumes the CLEAR.
    """

    def test_transient_merge_response_is_retried_then_succeeds(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(merge_responses=_transient_merge_responses(fail_times=2))

        with sleep_recorded():
            outcome = _run(clear, stub)

        assert len(stub.merge_payloads) == 3, "the transient merge response was not retried to success"
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).count() == 1
        assert outcome.merged_sha == "merged0deadbeef"

    def test_transient_failure_until_exhausted_escalates_without_consuming_clear(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(merge_responses=_transient_merge_responses(fail_times=None))

        with sleep_recorded(), pytest.raises(MergeTransientError, match="transient"):
            _run(clear, stub)

        assert len(stub.merge_payloads) >= 3, "the transient merge response was not retried before escalating"
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None
        assert not MergeAudit.objects.filter(clear=clear).exists()

    def test_policy_refusal_is_not_retried_and_escalates(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(**_POLICY_REFUSAL)

        with sleep_recorded() as sleep, pytest.raises(MergePreconditionError, match="failed"):
            _run(clear, stub)

        assert len(stub.merge_payloads) == 1, "a policy refusal must NOT be retried"
        sleep.assert_not_called()
        clear.refresh_from_db()
        assert clear.consumed_at is None

    def test_head_moved_is_not_retried(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = GitLabApiStub(**_HEAD_MOVED)

        with sleep_recorded(), pytest.raises(MergeHeadMovedError):
            _run(clear, stub)

        assert len(stub.merge_payloads) == 1, "a head-moved refusal must NOT be retried"

    def test_transient_response_that_actually_landed_reconciles_no_second_merge(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)

        class _LandedButResponseLost(GitLabApiStub):
            def put_response(
                self, endpoint: str, payload: dict[str, object] | None = None, *, idempotent: bool = True
            ) -> httpx.Response:
                response = super().put_response(endpoint, payload, idempotent=idempotent)
                self.state = "merged"
                return response

        stub = _LandedButResponseLost(
            merge_responses=[gitlab_response(httpx.codes.BAD_GATEWAY, "")], merge_sha="landed0commit"
        )

        with sleep_recorded():
            outcome = _run(clear, stub)

        assert len(stub.merge_payloads) == 1, "the merge must not be re-issued once it has landed"
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert outcome.merged_sha == "landed0commit"

    def test_execute_bound_merge_classifies_empty_output_as_transient(self) -> None:
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        stub = GitLabApiStub(merge_responses=_transient_merge_responses(fail_times=None))

        with sleep_recorded(), patch_gitlab(stub), pytest.raises(MergeTransientError, match="transient"):
            execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)

        assert len(stub.merge_payloads) >= 3, "an empty/truncated merge response was not retried"


class TestExecuteBoundMergeLiveFloor(TestCase):
    """The not-draft + FAILED-live-CI floor at the ``execute_bound_merge`` chokepoint.

    The solo-overlay bypass (``merge_pr_bound`` → ``execute_bound_merge``)
    runs NO ``assert_merge_preconditions``, so a green→red / open→draft flip in the
    TOCTOU window between the sweep's snapshot and the PUT must still refuse. These call
    the primitive directly (no CLEAR/keystone) with a green verdict seeded for the
    gate, so the ONLY thing standing between the call and the merge is the floor.
    """

    def test_draft_flip_between_snapshot_and_put_is_refused(self) -> None:
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        stub = GitLabApiStub(draft=True)
        with patch_gitlab(stub), pytest.raises(MergePreconditionError, match="draft"):
            execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)
        assert _merge_calls(stub) == [], "a draft MR must be refused BEFORE the bound-merge PUT"

    def test_ci_flip_to_failed_between_snapshot_and_put_is_refused(self) -> None:
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        stub = GitLabApiStub(pipeline_status="failed")
        with patch_gitlab(stub), pytest.raises(MergePreconditionError, match="failed"):
            execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)
        assert _merge_calls(stub) == [], "a FAILED head pipeline must be refused BEFORE the PUT"

    def test_not_draft_and_ci_green_proceeds(self) -> None:
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        stub = GitLabApiStub()
        with patch_gitlab(stub):
            merged_sha = execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)
        assert merged_sha
        assert _merge_calls(stub), "a green, not-draft head must reach the bound-merge PUT"


class TestExecuteBoundMergeRecordsTheLanding(TestCase):
    """Every route out of the chokepoint stamps the ledger, and none can be blocked by it.

    The keystone post hook used to be the only writer, so the sweep's CLEAR-less
    routes — which reach the forge through this primitive with no keystone at all —
    left the row reading ``open`` forever.
    """

    def _row(self, pr_id: int = 859) -> PullRequest:
        # The ledger row IS what resolves the ticket for the rubric gate here (there is no
        # CLEAR), so the audited bypass stands in for the verifier's grade.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)
        return PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/souliane/teatree/-/merge_requests/{pr_id}",
            repo="souliane/teatree",
            iid=str(pr_id),
        )

    def test_a_keystoneless_bound_merge_marks_the_row(self) -> None:
        row = self._row()
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        with patch_gitlab(GitLabApiStub()):
            execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)

        row.refresh_from_db()
        assert row.state == PullRequest.State.MERGED

    def test_a_ledger_write_failure_never_loses_the_merged_sha(self) -> None:
        """Record-and-proceed: the forge merge is irreversible, so this cannot raise."""
        self._row()
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        with (
            patch_gitlab(GitLabApiStub()),
            patch(
                "teatree.core.models.pull_request.PullRequestQuerySet.record_forge_merge",
                side_effect=database_failure(),
            ),
        ):
            merged_sha = execute_bound_merge(ref=PrRef(slug="souliane/teatree", pr_id=859), expected_head_oid=_SHA)

        assert merged_sha


def _run_git(*args: str, cwd: Path) -> None:
    subprocess.run([_GIT, "-C", str(cwd), *args], check=True, capture_output=True)


class TestMergeKeystoneTearsDownWorktree(TestCase):
    """A successful ``ticket merge`` automatically tears down the ticket's worktree(s).

    Post-merge teardown must never be a manual step: when the §17.4 keystone
    advances the Ticket FSM to MERGED, the ``post_transition`` receiver enqueues
    ``execute_teardown`` which removes the git worktree, deletes the branch,
    drops the per-worktree DB, and reaps the Worktree row.

    The shape modelled here is the real post-squash-merge state: the branch's
    work is landed on origin/main as a new squash SHA (the forge squash-merge),
    while the source ref is never pushed. The analyze-before-wipe step proves the
    branch redundant by patch-id against origin/main and tears it down — no force
    bypass (CORRECTION 1): teardown wipes only because redundancy is PROVEN, never
    because a transition demanded it. Best-effort: a teardown that errors must
    never fail or roll back the already-successful merge.

    The forge and external database deletion are stubbed; the git worktree, the
    FSM, signal wiring, and teardown worker are real. No Postgres database is provisioned here.
    """

    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        # Bare repo acts as the shared remote (origin).
        self.remote = tmp_path / "remote.git"
        self.remote.mkdir()
        _run_git("init", "-q", "--bare", "-b", "main", cwd=self.remote)

        # Mirror the real layout: the source clone lives at
        # ``$T3_WORKSPACE_DIR/teatree`` (matching the ``repo_path``).
        self.repo_main = self.workspace / "souliane" / "teatree"
        self.repo_main.mkdir(parents=True)
        _run_git("init", "-q", "-b", "main", cwd=self.repo_main)
        _run_git("config", "user.email", "t@t", cwd=self.repo_main)
        _run_git("config", "user.name", "t", cwd=self.repo_main)
        _run_git("remote", "add", "origin", str(self.remote), cwd=self.repo_main)
        _run_git("commit", "--allow-empty", "-q", "-m", "initial", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

        self.branch = "ac-teatree-859-merge"
        self.wt_path = self.workspace / self.branch / "teatree"
        _run_git("worktree", "add", "-q", "-b", self.branch, str(self.wt_path), cwd=self.repo_main)
        # The post-squash-merge shape: a commit on the branch that exists on NO
        # remote (the source ref was deleted by the forge after the squash-merge).
        (self.wt_path / "file.txt").write_text("merged work", encoding="utf-8")
        _run_git("add", "file.txt", cwd=self.wt_path)
        _run_git("config", "user.email", "t@t", cwd=self.wt_path)
        _run_git("config", "user.name", "t", cwd=self.wt_path)
        _run_git("commit", "-q", "-m", "merged work", cwd=self.wt_path)
        # Land the same content on origin/main as a distinct squash SHA (the forge
        # squash-merge), then leave the source ref unpushed: the branch's commit is
        # on NO remote, yet patch-id-equivalent to origin/main, so analyze-before-wipe
        # proves it redundant and the keystone tears it down without any force bypass.
        _run_git("checkout", "-q", "main", cwd=self.repo_main)
        _run_git("merge", "-q", "--squash", self.branch, cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "squash: merged work (#859)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

    def _merged_ticket_with_worktree(self) -> Ticket:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/859",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch=self.branch,
            extra={"worktree_path": str(self.wt_path)},
        )
        return ticket

    def _merge(self, clear: MergeClear) -> MergeOutcome:
        # ``execute_teardown`` is enqueued via ``transaction.on_commit`` in the
        # post_transition receiver, so under ``TestCase``'s outer transaction the
        # callback only fires inside ``captureOnCommitCallbacks(execute=True)``.
        with (
            override_settings(**IMMEDIATE_BACKEND),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch("teatree.core.cleanup.cleanup.clone_root", return_value=self.workspace),
            patch("teatree.core.runners.teardown.clone_root", return_value=self.workspace),
            patch("teatree.core.cleanup.cleanup.get_overlay_for_worktree") as cleanup_overlay,
            patch_gitlab(PrBodiesClient({str(clear.pr_id): MR_DESCRIPTION}, closed_by={859: clear.pr_id})),
            self.captureOnCommitCallbacks(execute=True),
        ):
            cleanup_overlay.return_value.cleanup_steps.return_value = []
            cleanup_overlay.return_value.config.teardown_removes_pass_entries = False
            return merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

    def test_successful_merge_tears_down_the_worktree(self) -> None:
        ticket = self._merged_ticket_with_worktree()
        clear = _clear(ticket, slug="souliane/teatree")
        database = ticket.worktrees.get().db_name

        with patch("teatree.core.cleanup.cleanup.drop_db") as drop_db:
            outcome = self._merge(clear)

        drop_db.assert_called_once()
        assert drop_db.call_args.args == (database,)

        ticket.refresh_from_db()
        assert outcome.ticket_state == Ticket.State.MERGED
        assert ticket.state == Ticket.State.MERGED
        # The git worktree is gone from disk and the Worktree row is reaped.
        assert not self.wt_path.exists(), "the merged ticket's git worktree was not torn down"
        assert not Worktree.objects.filter(branch=self.branch).exists()

    def test_teardown_error_does_not_fail_the_merge(self) -> None:
        # Best-effort: a teardown step that errors (a DB drop timeout, an overlay
        # cleanup hook failure) must NEVER fail or roll back the already-successful
        # merge — the ticket stays MERGED and the merge outcome stands.
        ticket = self._merged_ticket_with_worktree()
        clear = _clear(ticket, slug="souliane/teatree")

        with patch(
            "teatree.core.cleanup.cleanup._drop_worktree_db",
            side_effect=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("dropdb timed out")),
        ):
            outcome = self._merge(clear)

        ticket.refresh_from_db()
        clear.refresh_from_db()
        # The merge succeeded and stands despite the teardown step error.
        assert outcome.ticket_state == Ticket.State.MERGED
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).exists()


class TestNoSquashMerge(TestCase):
    """``ticket merge --no-squash`` lands a merge commit and says so on the consumed CLEAR."""

    def _attempt(
        self, stub: GitLabApiStub, *, clear_fields: dict[str, object] | None = None, **options: object
    ) -> MergeClear:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket, **(clear_fields or {}))
        with patch_gitlab(stub):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop", **options)
        clear.refresh_from_db()
        return clear

    def _squashed(self, stub: GitLabApiStub, **options: object) -> tuple[object, MergeClear]:
        clear = self._attempt(stub, **options)
        (payload,) = stub.merge_payloads
        return payload["squash"], clear

    def test_no_squash_lands_a_merge_commit_and_records_it_on_the_clear(self) -> None:
        squashed, clear = self._squashed(GitLabApiStub(project=_MERGE_COMMIT_PROJECT), squash=False)

        assert squashed is False
        assert clear.merged_without_squash is True

    def test_the_default_squashes_an_ordinary_diff_and_records_nothing(self) -> None:
        squashed, clear = self._squashed(GitLabApiStub())

        assert squashed is True
        assert clear.merged_without_squash is False

    def test_a_shape_that_cannot_be_decided_because_the_diff_is_unreadable_is_refused(self) -> None:
        stub = GitLabApiStub(changed_paths=())
        owner = "gitlab:casey"
        register_owner_aliases("casey")

        with pytest.raises(MergePreconditionError, match="merge shape"):
            self._attempt(
                stub,
                human_authorized=owner,
                clear_fields={"blast_class": MergeClear.BlastClass.SUBSTRATE, "human_authorizer": owner},
            )

        assert stub.merge_payloads == []


class TestAReconcileKeepsTheBoundMergeMode(TestCase):
    """A retry that only reconciles a landed merge records the mode that merge actually used."""

    def _lose_the_post_hook(self, clear: MergeClear, stub: GitLabApiStub, *, squash: bool) -> None:
        boom = RuntimeError("post hook lost")
        with (
            patch_gitlab(stub),
            patch("teatree.core.merge.execution.record_merge_and_advance", side_effect=boom),
            pytest.raises(RuntimeError, match="post hook lost"),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop", squash=squash)

    def _reconcile(self, clear: MergeClear, stub: GitLabApiStub, *, squash: bool) -> MergeClear:
        with patch_gitlab(stub):
            merge_ticket_pr(
                clear=MergeClear.objects.get(pk=clear.pk), executing_loop_identity="merge-loop", squash=squash
            )
        clear.refresh_from_db()
        return clear

    def test_a_no_squash_merge_reconciled_by_a_default_retry_stays_no_squash(self) -> None:
        clear = _clear(Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED))
        stub = GitLabApiStub(project=_MERGE_COMMIT_PROJECT)
        self._lose_the_post_hook(clear, stub, squash=False)

        assert self._reconcile(clear, stub, squash=True).merged_without_squash is True

    def test_a_squash_merge_reconciled_by_a_no_squash_retry_stays_squashed(self) -> None:
        clear = _clear(Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED))
        stub = GitLabApiStub(project=_MERGE_COMMIT_PROJECT)
        self._lose_the_post_hook(clear, stub, squash=True)

        assert self._reconcile(clear, stub, squash=False).merged_without_squash is False
