"""The CLEAR→MergeClear contract: issuance seam + sanctioned human-substrate merge.

#863 added the *consume* side (``t3 <overlay> ticket merge <clear_id>``) and the
prohibition guard, but left two gaps in the orchestrator-decides /
loop-executes topology (BLUEPRINT §17.4):

Gap 1 — No issuance seam. There was no ``t3`` command for an orchestrator to
record a per-diff CLEAR as a durable ``MergeClear`` row the loop can act on by
id. ``ticket clear`` is that seam (§17.4.2 — the orchestrator's only merge
output is a ``MergeClear`` row; §17.8 clause 3 — it must be independently
reviewed, so the issuer cannot equal the executing loop and a maker/loop role
cannot issue it).

Gap 2 — No sanctioned human-substrate merge. ``assert_merge_preconditions``
refuses ``blast_class == substrate`` unconditionally — correct for the loop,
but BLUEPRINT invariant 8 says even a human/owner merge must go through a
sanctioned ``t3`` path, never raw ``gh``. ``human_authorizer`` + ``ticket
merge --human-authorized`` is that path: a substrate CLEAR a human explicitly
authorised still merges through the same SHA-bound, audited transition, just
with the human decision recorded durably.

Only the unstoppable external — the GitLab HTTP client — is stubbed; every
teatree model / FSM / DB write is real.
"""

import hashlib
import io
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast
from unittest.mock import Mock, patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.backend_registry import get_backend_provider
from teatree.core.factory.report import ReportKind
from teatree.core.merge import MergePreconditionError, assert_merge_preconditions, merge_ticket_pr, resolve_pr_repo_slug
from teatree.core.merge.authorization import assert_review_verdict_gate
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import (
    ClearIssuanceError,
    ClearRequest,
    ConfigSetting,
    MergeAudit,
    MergeClear,
    OperatorIdentity,
    PullRequest,
    ReviewVerdict,
    Ticket,
)
from teatree.core.models.known_issue import KnownIssue
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.mcp.write_tools import _pr_merge
from teatree.utils.pr_ref import PrRef
from tests._fake_gitlab_merge_request import reading_the_car_as_the_default_instance
from tests._gitlab_merge_stub import GitLabApiStub
from tests._owner_aliases import register_owner_aliases
from tests._scoped_sleep import sleep_recorded
from tests._substrate_grant import record_substrate_auto_merge_grant
from tests.factories import waive_rubric
from tests.teatree_core.conftest import (
    OPEN_MR_HEAD,
    OpenMergeRequestClient,
    record_merge_prerequisites_for_test,
    seed_merge_safe_verdict,
)

pytestmark = pytest.mark.usefixtures(
    "readable_ship_tree", "opened_gitlab_forge", "running_clone_on_gitlab", "factory_scene"
)


def _own_car_unknown_rows() -> list[KnownIssue]:
    return list(KnownIssue.objects.open().filter(kind=ReportKind.OWN_TRAIN_CAR_UNKNOWN))


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # Public-repo author gate — exercised by test_merge_execution_author_gate;
    # these pre-date it and target other concerns, so it is a no-op here.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


_SHA = "c" * 40
_TRAIN_MR = "https://gitlab.com/souliane/teatree/-/merge_requests/861"
_LANDED = "landed00deadbeef"


def _refused_clear(*args: object, **kwargs: object) -> str:
    """The stderr of a refused ``ticket clear``, asserting the nonzero exit."""
    err = io.StringIO()
    with pytest.raises(SystemExit) as exc:
        call_command("ticket", "clear", *args, stderr=err, **kwargs)
    assert exc.value.code == 1
    return err.getvalue()


@contextmanager
def _overlay_autonomy(overlay: str, autonomy: str) -> Generator[None]:
    """Stage ``overlay``'s ``autonomy`` and wire it in.

    ``autonomy`` is DB-home (no ``T3_*`` env var), staged in the
    ``ConfigSetting`` store scoped to the overlay.
    """
    row = ConfigSetting.objects.set_value("autonomy", autonomy, scope=overlay)
    try:
        yield
    finally:
        row.delete()


@contextmanager
def _overlay_standing_signoff(overlay: str, *, autonomy: str, require_human_approval_to_merge: bool) -> Generator[None]:
    """Stage ``overlay``'s ``autonomy`` AND ``require_human_approval_to_merge`` together.

    Both are DB-home so they are staged as ``ConfigSetting`` rows scoped
    to the overlay. This wires the canonical documented auto-merge knobs
    (``mode = auto`` is collapsed in by ``autonomy``/the resolver) so a test can
    pin the exact owner statement: e.g. ``autonomy = babysit`` (default, never
    flipped) + ``require_human_approval_to_merge = false`` (the owner's explicit
    "no per-PR human merge approval" grant).
    """
    autonomy_row = ConfigSetting.objects.set_value("autonomy", autonomy, scope=overlay)
    approval_row = ConfigSetting.objects.set_value(
        "require_human_approval_to_merge", require_human_approval_to_merge, scope=overlay
    )
    try:
        yield
    finally:
        approval_row.delete()
        autonomy_row.delete()


def _merge_stub(*, draft: bool = False) -> GitLabApiStub:
    return GitLabApiStub(sha=_SHA, merge_sha=_LANDED, draft=draft)


@contextmanager
def _forge_serves(stub: GitLabApiStub) -> Generator[None]:
    with patch.object(get_backend_provider(), "build_gitlab_host", lambda **_: GitLabCodeHost(client=stub)):
        yield


class TestClearIssuanceSeam(TestCase):
    """``t3 ... ticket clear`` records the orchestrator's per-diff CLEAR."""

    @pytest.fixture(autouse=True)
    def _forge(self, opened_gitlab_forge: OpenMergeRequestClient) -> None:
        self.forge = opened_gitlab_forge

    def test_clear_records_actor_kind_and_delegation(self) -> None:
        clear = MergeClear.issue(
            ClearRequest(
                pr_id=858,
                slug="souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                actor_kind="factory_loop",
                delegation="standing:substrate_auto_merge",
            )
        )

        assert clear.actor_kind == "factory_loop"
        assert clear.delegation == "standing:substrate_auto_merge"

    def test_factory_loop_clear_needs_a_named_delegation_source(self) -> None:
        with pytest.raises(ClearIssuanceError, match="delegation"):
            MergeClear.issue(
                ClearRequest(
                    pr_id=858,
                    slug="souliane/teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    actor_kind="factory_loop",
                    delegation="none",
                )
            )

    def test_factory_refuses_held_head_without_command_guard(self) -> None:
        ReviewVerdict.record(
            pr_id=859,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            verdict="hold",
            reviewer_identity="cold-reviewer-a",
        )

        with pytest.raises(ClearIssuanceError, match="standing HOLD"):
            MergeClear.issue(
                ClearRequest(
                    pr_id=859,
                    slug="souliane/teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer-b",
                )
            )

        assert not MergeClear.objects.filter(pr_id=859).exists()

    def test_clear_under_holding_identity_keeps_hold_and_writes_no_clear(self) -> None:
        held = ReviewVerdict.record(
            pr_id=859,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity="cold-reviewer",
        )
        refusal = _refused_clear(
            "859",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="docs",
        )
        held.refresh_from_db()
        assert str(held.pk) in refusal
        assert held.verdict == ReviewVerdict.Verdict.HOLD
        assert ReviewVerdict.objects.for_pr("souliane/teatree", 859).count() == 1
        assert not MergeClear.objects.filter(pr_id=859).exists()

    def test_clear_creates_actionable_mergeclear_row(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "859",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            ),
        )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.is_actionable()
        assert clear.reviewer_identity == "cold-reviewer"
        assert clear.reviewed_sha == _SHA
        assert clear.blast_class == MergeClear.BlastClass.DOCS
        assert clear.ticket_id == ticket.pk

    def test_ticketless_clear_records_the_named_forge(self) -> None:
        """A managed-repo MR with no teatree Ticket names its forge, reads its live head once and stays mergeable."""
        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "120",
                    "acme-eng/widget-api",
                    reviewed_sha=OPEN_MR_HEAD,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="logic",
                    forge="gitlab",
                ),
            )
        assert self.forge.get_calls == ["projects/acme-eng%2Fwidget-api/merge_requests/120"]
        assert result["issued"]
        assert result["host_kind"] == "gitlab"
        assert MergeClear.objects.get(pk=result["clear_id"]).host_kind == "gitlab"

    def test_a_clear_on_a_forge_no_login_reads_is_refused_and_writes_no_row(self) -> None:
        with patch("teatree.core.merge.ci_rollup.code_host_for_url", return_value=None):
            refusal = _refused_clear(
                "120",
                "acme-eng/widget-api",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                forge="github",
            )

        assert "no GitHub login can read" in refusal
        assert not MergeClear.objects.exists()

    def test_ticketless_clear_with_an_unresolvable_forge_writes_no_row(self) -> None:
        """The refusal happens BEFORE issuance, so no orphan ratchets the S4 stale-CLEAR signal."""
        with patch("teatree.core.merge.host_kind._running_clone_origin", return_value=""):
            refusal = _refused_clear(
                "120",
                "acme-eng/widget-api",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
            )
        assert "could not resolve the forge" in refusal
        assert not MergeClear.objects.filter(pr_id=120).exists()
        assert not ReviewVerdict.objects.filter(pr_id=120).exists()

    def test_clear_refuses_an_unknown_forge(self) -> None:
        refusal = _refused_clear(
            "154",
            "acme-eng/widget-api",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="logic",
            forge="bitbucket",
        )
        assert "unknown forge 'bitbucket'" in refusal
        assert not MergeClear.objects.filter(pr_id=154).exists()

    def test_clear_without_ticket_id_adopts_the_prs_owning_ticket(self) -> None:
        # ``--ticket-id`` is optional and no caller passes it, so a CLEAR was born
        # with no FSM for the keystone to advance. The PR knows its own ticket.
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        PullRequest.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            url="https://gitlab.com/souliane/teatree/-/merge_requests/860",
            repo="souliane/teatree",
            iid="860",
        )
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "860",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
            ),
        )
        assert result["ticket_id"] == ticket.pk
        assert MergeClear.objects.get(pk=result["clear_id"]).ticket_id == ticket.pk

    def test_clear_for_an_unlinked_pr_stays_ticketless(self) -> None:
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "862",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
            ),
        )
        assert "ticket_id" not in result
        assert MergeClear.objects.get(pk=result["clear_id"]).ticket_id is None

    def test_clear_then_merge_round_trip(self) -> None:
        """The seam closes the loop: issue a CLEAR, the loop merges by its id."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        record_merge_prerequisites_for_test(ticket, _SHA)
        issued = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "861",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket_id=int(ticket.pk),
            ),
        )
        with (
            _forge_serves(_merge_stub()),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
        ):
            merged = cast(
                "dict[str, object]",
                call_command("ticket", "merge", str(issued["clear_id"]), loop_identity="merge-loop"),
            )
        ticket.refresh_from_db()
        assert merged["merged"]
        assert ticket.state == Ticket.State.MERGED
        assert MergeAudit.objects.get(clear_id=issued["clear_id"]).forge_account == "merge-bot"

    def _joins_the_train(
        self, *own_car: object, train_join_status: int = 201, riding_before: object = None
    ) -> dict[str, str]:
        """The join record after a train join, empty for none; its car reads *riding_before*, then each *own_car*."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            url=_TRAIN_MR,
            repo="souliane/teatree",
            iid="861",
        )
        waive_rubric(ticket)
        record_merge_prerequisites_for_test(ticket, _SHA)
        issued = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "861",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket_id=int(ticket.pk),
            ),
        )
        car_read = Mock(side_effect=[riding_before, *own_car, *own_car[-1:] * 9])
        stub = GitLabApiStub(
            sha=_SHA,
            merge_sha=_LANDED,
            project={"merge_trains_enabled": True},
            train_join_status=train_join_status,
            web_url=_TRAIN_MR,
        )
        with (
            _forge_serves(stub),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
            reading_the_car_as_the_default_instance(),
            patch.object(GitLabMergeRequest, "for_url", return_value=Mock(train_car=car_read)),
            sleep_recorded(),
        ):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "merge", str(issued["clear_id"]), loop_identity="merge-loop"),
            )
        ticket.refresh_from_db()
        assert (result["merged"], result["escalation_kind"]) == (False, "merge_train")
        assert "joined the merge train" in str(result["error"])
        self.merge_error = str(result["error"])
        self.reads_after_the_join = car_read.call_count - 1
        assert "projects/souliane%2Fteatree/merge_trains/merge_requests/861" in stub.calls
        assert not [call for call in stub.calls if call.endswith("/merge")]
        assert stub.merge_payloads[-1]["sha"] == _SHA
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert MergeClear.objects.get(pk=issued["clear_id"]).consumed_at is None
        return ((ticket.extra or {}).get("merge_train_scanned_text") or {}).get("souliane/teatree#861", {})

    def test_a_train_join_records_the_requests_own_car_and_not_one_of_the_cars_the_answer_lists(self) -> None:
        assert self._joins_the_train({"id": 7, "status": "idle"}) == {
            "head": _SHA,
            "digest": hashlib.sha256(b"Tidy the widget\n\nTidies the widget.").hexdigest(),
            "car": "7",
        }

    def test_a_car_already_riding_before_the_join_is_never_recorded_as_the_factorys(self) -> None:
        a_persons_car = {"id": 7, "status": "idle"}

        assert self._joins_the_train(a_persons_car, riding_before=a_persons_car) == {}
        assert "it lands once the train passes" in self.merge_error
        assert not _own_car_unknown_rows()

    def test_a_car_read_that_fails_before_the_join_never_claims_the_car_found_after_it(self) -> None:
        joined = self._joins_the_train({"id": 7, "status": "idle"}, riding_before=httpx.ReadTimeout("forge hiccup"))

        assert (joined["head"], joined["car"]) == (_SHA, "")
        assert "could not identify its own car" in self.merge_error
        assert len(_own_car_unknown_rows()) == 1

    def test_a_request_address_unread_before_the_join_never_claims_the_car_found_after_it(self) -> None:
        a_persons_car = {"id": 7, "status": "idle"}
        unread_first = iter([""])

        with patch.object(CodeHostQuery, "pr_web_url", lambda _query: next(unread_first, _TRAIN_MR)):
            joined = self._joins_the_train(a_persons_car, riding_before=a_persons_car)

        assert (joined["head"], joined["car"]) == (_SHA, "")

    def test_a_car_the_forge_names_only_on_a_later_read_is_recorded(self) -> None:
        joined = self._joins_the_train(httpx.ReadTimeout("slow"), None, {"id": 7, "status": "idle"})

        assert joined["car"] == "7"
        assert self.reads_after_the_join == 3
        assert "it lands once the train passes" in self.merge_error
        assert not _own_car_unknown_rows()

    def test_a_join_whose_car_cannot_be_read_afterwards_records_its_own_car_as_unknown(self) -> None:
        with self.assertLogs("teatree.core.merge.train_scan", "WARNING") as logged:
            joined = self._joins_the_train(httpx.ReadTimeout("the car read timed out"))

        assert (joined["head"], joined["car"]) == (_SHA, "")
        assert self.reads_after_the_join == 3
        assert "could not identify its own car" in self.merge_error
        assert "it lands once the train passes" not in self.merge_error
        assert any(_TRAIN_MR in line for line in logged.output)
        [row] = _own_car_unknown_rows()
        assert _TRAIN_MR in row.summary

    def test_a_car_read_that_outlasts_the_read_budget_is_not_tried_again(self) -> None:
        with patch("teatree.core.merge.train_scan._CAR_READ_BUDGET_SECONDS", 0):
            joined = self._joins_the_train(httpx.ReadTimeout("the forge does not answer"))

        assert (joined["car"], self.reads_after_the_join) == ("", 1)
        assert len(_own_car_unknown_rows()) == 1

    def test_a_car_read_failing_in_a_way_the_hook_does_not_expect_still_reports_the_join(self) -> None:
        joined = self._joins_the_train(ValueError("an answer no car can be read from"))

        assert (joined["head"], joined["car"]) == (_SHA, "")
        assert len(_own_car_unknown_rows()) == 1

    def test_a_join_the_forge_only_scheduled_records_no_car(self) -> None:
        joined = self._joins_the_train(None, train_join_status=202)

        assert (joined["head"], joined["car"]) == (_SHA, "")

    def test_verdict_record_failure_rolls_back_the_issued_clear(self) -> None:
        """F3.2: issuance + verdict are atomic — a verdict failure leaves NO phantom CLEAR.

        Before the fix, ``MergeClear.issue`` committed the row, then a
        ``ReviewVerdict.record`` failure surfaced as a raw traceback — leaving an
        issued CLEAR with no matching merge-safe verdict (a phantom ``review
        status`` would later read as merge-safe). Now both run inside one
        ``transaction.atomic``, so the CLEAR is rolled back with the verdict.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        with patch.object(ReviewVerdict, "record", side_effect=ClearIssuanceError("verdict store unavailable")):
            refusal = _refused_clear(
                "864",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            )
        assert "verdict store unavailable" in refusal
        # The CLEAR row was rolled back with the failed verdict — no orphan.
        assert MergeClear.objects.count() == 0
        assert ReviewVerdict.objects.count() == 0

    def test_clear_issuer_equal_to_executing_loop_is_refused(self) -> None:
        """§17.8 clause 3: a CLEAR cannot be issued by the loop that will execute it."""
        refusal = _refused_clear(
            "862",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="merge-loop",
            gh_verify_result="green",
            blast_class="docs",
        )
        assert "merge-loop" in refusal
        assert MergeClear.objects.count() == 0

    def test_clear_with_maker_reviewer_is_refused(self) -> None:
        """A maker/coding-agent/loop role cannot self-attest its own review."""
        for maker in ("maker:coding", "coding-agent", "loop"):
            with self.subTest(maker=maker):
                refusal = _refused_clear(
                    "863",
                    "souliane/teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity=maker,
                    gh_verify_result="green",
                    blast_class="docs",
                )
                assert "reviewer" in refusal.lower()
        assert MergeClear.objects.count() == 0

    def test_clear_rejects_unknown_blast_class(self) -> None:
        refusal = _refused_clear(
            "864",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="enormous",
        )
        assert "blast_class" in refusal
        assert MergeClear.objects.count() == 0

    def test_clear_with_unknown_ticket_id_is_refused(self) -> None:
        refusal = _refused_clear(
            "868",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="docs",
            ticket_id=999999,
        )
        assert "not found" in refusal
        assert MergeClear.objects.count() == 0

    def test_clear_rejects_unknown_gh_verify_result(self) -> None:
        refusal = _refused_clear(
            "866",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="maybe",
            blast_class="docs",
        )
        assert "gh_verify_result" in refusal
        assert MergeClear.objects.count() == 0

    def test_clear_rejects_empty_reviewer_identity(self) -> None:
        refusal = _refused_clear(
            "867",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="   ",
            gh_verify_result="green",
            blast_class="docs",
        )
        assert "reviewer_identity is required" in refusal
        assert MergeClear.objects.count() == 0

    def test_clear_rejects_branch_ref_instead_of_sha(self) -> None:
        """``reviewed_sha`` binds to an exact tree — a branch ref is not a SHA."""
        refusal = _refused_clear(
            "865",
            "souliane/teatree",
            reviewed_sha="main",
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="docs",
        )
        assert "sha" in refusal.lower()
        assert MergeClear.objects.count() == 0

    def test_clear_normalizes_mixed_case_sha_to_lowercase(self) -> None:
        """Mixed-case 40-char SHAs are accepted but stored in canonical lowercase.

        The merge-time gate compares against the forge's lowercase head SHA
        — persisting the mixed-case input verbatim would produce the same
        silent-failure mode this issue closes for truncated SHAs.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        mixed_case = "ABCDEF1234567890abcdef1234567890ABCDEF12"
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "1163",
                "souliane/teatree",
                reviewed_sha=mixed_case,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            ),
        )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.reviewed_sha == mixed_case.lower()

    def test_clear_rejects_truncated_sha_with_actionable_diagnostic(self) -> None:
        """A short hex SHA is unmergeable from birth — refuse at issuance.

        The merge-time gate compares ``reviewed_sha`` against the full 40-char
        head SHA the forge reports. A truncated SHA can never satisfy
        that equality — the CLEAR would be unusable on day one. The diagnostic
        must tell the operator what was passed (truncated form + length), what
        is required (full 40-char SHA), and where to find it.
        """
        truncated = "abc1234"
        error = _refused_clear(
            "1162",
            "souliane/teatree",
            reviewed_sha=truncated,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="docs",
        )
        assert truncated in error
        assert f"length={len(truncated)}" in error
        assert "40" in error
        assert "git rev-parse HEAD" in error or "headRefOid" in error
        assert MergeClear.objects.count() == 0

    def test_clear_accepts_reviewed_sha_as_named_option(self) -> None:
        """#1231: ``--reviewed-sha`` is the canonical named flag.

        Positional invocation was a footgun — operators sliced the SHA
        between ``slug`` and the named ``--reviewer-identity`` flag and
        produced unreadable command lines during keystone clear+merge
        sessions. The named form makes every CLEAR field a named flag,
        consistent with the rest of the surface.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "1231",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            ),
        )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.reviewed_sha == _SHA

    def test_clear_without_reviewed_sha_exits_nonzero(self) -> None:
        """#1231: omitting ``--reviewed-sha`` exits non-zero so shell automation sees the failure.

        The option needs a default for ``call_command`` to accept it as a
        kwarg (django-typer requires defaults on ``Annotated`` options),
        so the runtime check is what makes the flag effectively required.
        Codex flagged the soft-fail variant: a zero-exit refusal hid the
        failure from any script piping the CLEAR through `&&`. Same
        ``stderr + SystemExit(1)`` shape as the sibling refusals in this
        command (`_resolve_ticket`, `context_add`).
        """
        with pytest.raises(SystemExit) as excinfo:
            call_command(
                "ticket",
                "clear",
                "1232",
                "souliane/teatree",
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
            )
        assert excinfo.value.code == 1
        assert MergeClear.objects.count() == 0


class _WithTheAdminWhoAuthorizes(TestCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases("casey")


class TestSubstrateStaysHumanMergeOnly(_WithTheAdminWhoAuthorizes):
    """The loop never auto-merges substrate; an un-authorised substrate CLEAR holds."""

    def test_substrate_clear_without_human_authorizer_is_held(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=870,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        with (
            _forge_serves(_merge_stub()),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert not MergeAudit.objects.filter(clear=clear).exists()

    def test_clear_command_can_record_human_authorizer_for_substrate(self) -> None:
        with patch("teatree.core.session_identity.runner_principal", return_value=("loop-runner", 42)):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "871",
                    "souliane/teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="substrate",
                    human_authorize="gitlab:casey",
                ),
            )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.human_authorizer == "gitlab:casey"
        assert clear.actor_kind == MergeClear.ActorKind.FACTORY_LOOP
        assert clear.delegation == "per_clear:gitlab:casey"

    def test_clear_command_refuses_an_actor_kind_that_disagrees_with_its_session(self) -> None:
        with patch.dict("os.environ", {"T3_AGENT_MAILBOX_SOCKET": "/tmp/test-mailbox"}):
            refusal = _refused_clear(
                "871",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                actor_kind="owner",
            )
        assert "actor kind" in refusal
        assert not MergeClear.objects.exists()

    def test_mailbox_path_without_runner_principal_cannot_claim_factory_actor(self) -> None:
        with (
            patch.dict("os.environ", {"T3_AGENT_MAILBOX_SOCKET": "/tmp/test-mailbox"}),
            patch("teatree.core.session_identity.runner_principal", return_value=None),
        ):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "873",
                    "souliane/teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="docs",
                ),
            )
        assert result["issued"]
        assert MergeClear.objects.get(pk=result["clear_id"]).actor_kind == MergeClear.ActorKind.HAND_SESSION

    def test_human_authorize_rejected_for_non_substrate(self) -> None:
        """``--human-authorize`` is meaningless off the substrate path — reject it loudly."""
        refusal = _refused_clear(
            "872",
            "souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="logic",
            human_authorize="gitlab:casey",
        )
        assert "substrate" in refusal
        assert MergeClear.objects.count() == 0


class TestSanctionedHumanSubstrateMerge(_WithTheAdminWhoAuthorizes):
    """A human-authorised substrate CLEAR merges through the SAME t3 transition."""

    def test_human_authorized_substrate_merges_and_records_authorizer(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=873,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer="gitlab:casey",
            actor_kind=MergeClear.ActorKind.FACTORY_LOOP,
            delegation="per_clear:gitlab:casey",
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        with (
            _forge_serves(_merge_stub()),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
        ):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "merge",
                    str(clear.pk),
                    loop_identity="merge-loop",
                    human_authorized="gitlab:casey",
                ),
            )
        clear.refresh_from_db()
        assert clear.merge_forge_account == "merge-bot"
        assert MergeAudit.objects.get(clear=clear).forge_account == "merge-bot"
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"]
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.required_checks_status == "green"

    def test_substrate_merge_without_human_authorized_flag_is_held(self) -> None:
        """Even an authorised CLEAR will not auto-merge: the human flag is mandatory at execute time."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=874,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer="gitlab:casey",
        )
        with _forge_serves(_merge_stub()):
            result = cast("dict[str, object]", call_command("ticket", "merge", str(clear.pk)))
        ticket.refresh_from_db()
        assert result["escalated"]
        assert not result["merged"]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_human_authorized_flag_must_match_recorded_authorizer(self) -> None:
        """The execute-time human flag must match the CLEAR's recorded authoriser."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=875,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer="gitlab:casey",
        )
        with _forge_serves(_merge_stub()):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "merge",
                    str(clear.pk),
                    human_authorized="someone-else",
                ),
            )
        ticket.refresh_from_db()
        assert result["escalated"]
        assert not result["merged"]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_human_authorized_flag_on_non_substrate_clear_is_refused(self) -> None:
        """The human-substrate escape hatch must not be usable to bypass loop review of logic PRs."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=876,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        with _forge_serves(_merge_stub()):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "merge",
                    str(clear.pk),
                    human_authorized="gitlab:casey",
                ),
            )
        ticket.refresh_from_db()
        assert result["escalated"]
        assert not result["merged"]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


class TestHumanAuthorizerMustBeAnActiveAdmin(TestCase):
    """Once an admin is registered, only an active admin's identity key unlocks a substrate merge."""

    def setUp(self) -> None:
        admin = get_user_model().objects.create(username="alice", is_superuser=True, is_staff=True)
        OperatorIdentity.objects.create(user=admin, platform="gitlab", handle="alice")
        colleague = get_user_model().objects.create(username="bob")
        OperatorIdentity.objects.create(user=colleague, platform="gitlab", handle="bob")

    def _merge(self, authorizer: str, *, pr_id: int) -> tuple[Ticket, dict[str, object]]:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=pr_id,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer=authorizer,
            actor_kind=MergeClear.ActorKind.FACTORY_LOOP,
            delegation=f"per_clear:{authorizer}",
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        with (
            _forge_serves(_merge_stub()),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
        ):
            result = call_command(
                "ticket", "merge", str(clear.pk), loop_identity="merge-loop", human_authorized=authorizer
            )
        ticket.refresh_from_db()
        return ticket, cast("dict[str, object]", result)

    def test_an_active_admin_authorizer_merges(self) -> None:
        ticket, result = self._merge("gitlab:alice", pr_id=891)
        assert result["merged"]
        assert ticket.state == Ticket.State.MERGED

    def test_an_unknown_authorizer_is_held(self) -> None:
        for pr_id, authorizer in ((892, "gitlab:mallory"), (893, "gitlab:casey"), (894, "gitlab:bob")):
            ticket, result = self._merge(authorizer, pr_id=pr_id)
            assert result["escalated"], authorizer
            assert not result["merged"], authorizer
            assert ticket.state == Ticket.State.REVIEW_REQUESTED, authorizer

    def test_a_deactivated_admin_authorizer_is_held(self) -> None:
        get_user_model().objects.filter(username="alice").update(is_active=False)
        OperatorIdentity.objects.create(
            user=get_user_model().objects.create(username="carol", is_superuser=True, is_staff=True),
            platform="gitlab",
            handle="carol",
        )
        ticket, result = self._merge("gitlab:alice", pr_id=895)
        assert not result["merged"]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_sole_admin_deactivated_holds_every_authorizer(self) -> None:
        get_user_model().objects.filter(username="alice").update(is_active=False)
        for pr_id, authorizer in ((896, "gitlab:alice"), (897, "gitlab:casey")):
            ticket, result = self._merge(authorizer, pr_id=pr_id)
            assert not result["merged"], authorizer
            assert ticket.state == Ticket.State.REVIEW_REQUESTED, authorizer


class TestAgentExecutesApprovedSubstrateMerge(_WithTheAdminWhoAuthorizes):
    """Binding correction: approval is the gate; the AGENT executes the merge.

    The user operates write-only and cannot perform a merge action. The
    sanctioned substrate path is therefore: a human records an explicit
    approval (``MergeClear.human_authorizer``) at CLEAR-issue time, and the
    AGENT then executes the merge via the ``t3 ... ticket merge <clear_id>
    --human-authorized <id>`` CLI — the same callable the durable loop runs.
    These tests assert no code path requires a human to *perform* the merge
    action; ``human_authorizer`` is a recorded approval identity, never an
    actor gate.
    """

    def test_agent_cli_invocation_executes_the_approved_substrate_merge(self) -> None:
        """The merge runs through the ordinary agent CLI path — no human actor step."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=877,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer="gitlab:casey",
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        # call_command is exactly what the durable loop / agent invokes for
        # `t3 <overlay> ticket merge`. No human-actor parameter exists; the
        # recorded approver is re-presented, the agent performs the merge.
        with _forge_serves(_merge_stub()):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "merge",
                    str(clear.pk),
                    loop_identity="merge-loop",
                    human_authorized="gitlab:casey",
                ),
            )
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"] is True
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        # The approval identity is durably recorded — it is the gate, not the actor.
        assert clear.human_authorizer == "gitlab:casey"

    def test_merge_executor_signature_has_no_human_actor_parameter(self) -> None:
        """Structural guarantee: the keystone executor takes no 'a human performs it' arg.

        Its human-related parameters are ``human_authorized`` (substrate approval)
        and ``expedite_authorized`` (PENDING-checks waiver) — each a recorded
        *approval* id re-presented for verification. ``squash`` is the merge mode, not an
        actor. There is no parameter whose presence means 'a human, not the agent,
        performs the merge'.
        """
        import inspect

        params = set(inspect.signature(merge_ticket_pr).parameters)
        assert params == {"clear", "executing_loop_identity", "human_authorized", "expedite_authorized", "squash"}


class TestPrMergeRedirectedToKeystone(TestCase):
    """The old ``t3 ... pr merge`` path is FSM-incoherent post-#863 and must refuse."""

    def test_pr_merge_refuses_and_points_at_keystone(self) -> None:
        err = io.StringIO()
        with pytest.raises(SystemExit) as exc_info:
            call_command("pr", "merge", "859", "souliane/teatree", stderr=err)
        assert exc_info.value.code == 1
        assert "ticket merge" in err.getvalue()
        assert "ticket clear" in err.getvalue()


def _substrate_clear(ticket: Ticket, **overrides: object) -> MergeClear:
    defaults: dict[str, object] = {
        "ticket": ticket,
        "pr_id": 1730,
        "slug": "souliane/teatree",
        "reviewed_sha": _SHA,
        "reviewer_identity": "cold-reviewer",
        "gh_verify_result": MergeClear.VerifyResult.GREEN,
        "blast_class": MergeClear.BlastClass.SUBSTRATE,
    }
    defaults.update(overrides)
    clear = MergeClear.objects.create(**defaults)
    record_merge_prerequisites_for_test(ticket, clear.reviewed_sha, slug=clear.slug, pr_id=clear.pr_id)
    # The merge-verdict gate needs the sibling verdict the real clear path
    # records (harmless on the held-substrate tests that refuse before the gate).
    seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
    return clear


def _assert_preconditions(clear: MergeClear, *, human_authorized: str = "", slug: str | None = None) -> object:
    with _forge_serves(_merge_stub()):
        return assert_merge_preconditions(
            clear=clear,
            executing_loop_identity="merge-loop",
            ref=PrRef(slug=clear.slug if slug is None else slug, pr_id=clear.pr_id),
            human_authorized=human_authorized,
        )


class TestFullAutonomySubstrateIsHeldAndPingedNotAutoMerged(_WithTheAdminWhoAuthorizes):
    """Under ``autonomy = full`` a SUBSTRATE clear is HELD for the owner, never auto-merged.

    The owner's directive: substrate (merge keystone, architecture spec,
    governance doc) must PING-and-HOLD so the owner sees and authorizes every
    such merge — even at ``autonomy = full``. The standing grant removes the
    per-PR human sign-off only for NON-substrate changes; a substrate clear under
    ``full`` raises the same ``MergePreconditionError`` (routed at the loop edge to
    the substrate-hold Slack ping). The only path that merges a substrate clear is
    a per-CLEAR ``human_authorizer`` re-presented at merge time. The quality/safety
    floor (independent cold-review, reviewed-SHA bind, CI-green, not-draft,
    maker≠checker) is untouched.
    """

    def test_full_autonomy_substrate_is_held_without_human_authorizer(self) -> None:
        """MUST-DENY: full + substrate + no authorizer is HELD (the standing grant excludes substrate)."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket)
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)

    def test_full_autonomy_substrate_is_held_end_to_end_no_auto_merge(self) -> None:
        """MUST-DENY end-to-end: the keystone merge HOLDS the substrate clear and leaves the FSM untouched.

        Pins the regression the fix closes: before the fix, ``autonomy = full``
        auto-merged this substrate clear SILENTLY (``merged`` True, FSM advanced,
        no ping). Now it is held (``merged`` False, escalated) so the loop edge can
        ping the owner.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1731)
        with (
            _overlay_autonomy("t3-teatree", "full"),
            _forge_serves(_merge_stub()),
        ):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "merge", str(clear.pk), loop_identity="merge-loop"),
            )
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"] is False
        assert result["escalated"] is True
        assert result["escalation_kind"] == "substrate"
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None

    def test_full_autonomy_substrate_with_human_authorizer_still_merges(self) -> None:
        """MUST-ALLOW: a per-CLEAR ``human_authorizer`` re-presented at merge is the unchanged substrate path."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1730, human_authorizer="gitlab:casey")
        with _overlay_autonomy("t3-teatree", "full"):
            precheck = _assert_preconditions(clear, human_authorized="gitlab:casey")
        assert precheck is not None

    def test_notify_autonomy_substrate_without_authorizer_still_refused(self) -> None:
        """MUST-DENY: notify (not full) keeps the per-PR human authorizer mandatory."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1732)
        with _overlay_autonomy("t3-teatree", "notify"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_babysit_autonomy_substrate_without_authorizer_still_refused(self) -> None:
        """MUST-DENY: babysit (the default) keeps the per-PR human authorizer mandatory."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1733)
        with _overlay_autonomy("t3-teatree", "babysit"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_full_autonomy_does_not_relax_maker_checker_floor(self) -> None:
        """MUST-DENY: full + reviewer==maker still refuses — the maker≠checker floor is intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1734, reviewer_identity="coding-agent")
        with (
            _overlay_autonomy("t3-teatree", "full"),
            pytest.raises(MergePreconditionError, match=r"non-reviewer role|independent cold reviewer"),
        ):
            _assert_preconditions(clear)

    def test_human_authorized_substrate_does_not_relax_sha_bind_floor(self) -> None:
        """MUST-DENY: a human-authorized substrate clear with head moved off reviewed_sha still refuses.

        The SHA-bind floor runs AFTER the substrate sign-off, so it is exercised
        with the per-CLEAR human authoriser present (the only substrate-merge
        path); the bind still fails closed on a moved head.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1735, reviewed_sha="d" * 40, human_authorizer="gitlab:casey")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="head moved"):
            _assert_preconditions(clear, human_authorized="gitlab:casey")

    def test_full_autonomy_does_not_relax_ci_green_floor(self) -> None:
        """MUST-DENY: full + FAILED recorded verdict still refuses — the CI floor is intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1736, gh_verify_result=MergeClear.VerifyResult.FAILED)
        with (
            _overlay_autonomy("t3-teatree", "full"),
            pytest.raises(MergePreconditionError, match="FAILED required check"),
        ):
            _assert_preconditions(clear)

    def test_full_autonomy_does_not_relax_not_draft_floor(self) -> None:
        """MUST-DENY: full + draft PR still refuses — the not-draft floor is intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1737)

        with (
            _overlay_autonomy("t3-teatree", "full"),
            _forge_serves(_merge_stub(draft=True)),
            pytest.raises(MergePreconditionError, match="draft"),
        ):
            assert_merge_preconditions(
                clear=clear,
                executing_loop_identity="merge-loop",
                ref=PrRef(slug=clear.slug, pr_id=clear.pr_id),
            )

    def test_full_on_other_overlay_does_not_leak(self) -> None:
        """MUST-DENY: full on overlay A never relaxes substrate on overlay B (B stays gated).

        The CLEAR targets a repo (``other-owner/other-repo``) that NO full
        overlay owns — repo identity resolves it to no full overlay, so
        ``t3-teatree`` standing full never leaks the carve-out onto it. (The
        repo identity, not the stored ``ticket.overlay``, is what scopes the
        carve-out — so this uses a foreign slug, not merely a foreign token on a
        t3-teatree-owned repo.)
        """
        ticket = Ticket.objects.create(overlay="t3-client", state=Ticket.State.REVIEW_REQUESTED)
        clear = _substrate_clear(ticket, pr_id=1738, slug="other-owner/other-repo")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, slug="other-owner/other-repo")

    def test_per_clear_human_authorizer_still_works_under_babysit(self) -> None:
        """A matching per-CLEAR ``human_authorizer`` is the unchanged path for non-full overlays."""
        ticket = Ticket.objects.create(overlay="t3-client", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=1739, human_authorizer="gitlab:casey")
        with _overlay_autonomy("t3-client", "babysit"):
            precheck = _assert_preconditions(clear, human_authorized="gitlab:casey")
        assert precheck is not None

    def test_full_autonomy_substrate_is_held_for_ticketless_clear_via_slug(self) -> None:
        """MUST-DENY: a ticket-less CLEAR whose slug resolves to the full overlay is STILL held (substrate)."""
        clear = _substrate_clear(None, pr_id=1740, slug="souliane/teatree")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)

    def test_full_autonomy_substrate_is_held_when_ticket_overlay_is_canonical_alias(self) -> None:
        """MUST-DENY: a ``ticket.overlay`` alias resolving to the full overlay is STILL held (substrate)."""
        ticket = Ticket.objects.create(overlay="teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _substrate_clear(ticket, pr_id=1741)
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)

    def test_babysit_autonomy_ticketless_clear_still_refused(self) -> None:
        """MUST-DENY: a ticket-less CLEAR under a below-full overlay keeps the per-PR sign-off."""
        clear = _substrate_clear(None, pr_id=1742, slug="souliane/teatree")
        with _overlay_autonomy("t3-teatree", "babysit"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)

    def test_full_autonomy_ticketless_clear_unresolvable_slug_refused(self) -> None:
        """MUST-DENY: a ticket-less CLEAR whose slug maps to no overlay fails closed."""
        clear = _substrate_clear(None, pr_id=1743, slug="unknown-owner/unknown-repo")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)


class TestBranchSlugClearResolvesOverlayFromRecoveredRepo(TestCase):
    """A branch-name-slug substrate CLEAR is held under ``full`` regardless of recovered repo.

    The loop issues ticket-less substrate CLEARs whose stored ``slug`` is a
    *branch name* (``merge-candidate-working-repos``), not ``owner/repo``. The
    merge keystone recovers the real ``owner/repo`` and threads it into
    ``assert_merge_preconditions`` as the ``slug`` kwarg. Substrate is HELD for the
    owner regardless of how the overlay resolves: even when the recovered repo's
    overlay stands at ``full``, a substrate CLEAR is held (ping-and-hold), never
    auto-merged. The recovered-repo overlay resolution still governs the NON-
    substrate standing grant (exercised elsewhere); for substrate it is moot.
    """

    def test_full_autonomy_branch_slug_substrate_held_via_recovered_repo(self) -> None:
        """MUST-DENY: a branch-name slug recovered to a full overlay's repo is STILL held (substrate)."""
        clear = _substrate_clear(None, pr_id=1750, slug="merge-candidate-working-repos")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, slug="souliane/teatree")

    def test_full_autonomy_branch_slug_without_recovered_repo_still_refused(self) -> None:
        """MUST-DENY: a branch-name slug with no recovered owner/repo fails closed.

        When the merge cannot recover a real repo (the recovered slug is still
        the branch name), the overlay is unresolvable — fail-closed: the per-PR
        human authoriser stays mandatory even under a full overlay.
        """
        clear = _substrate_clear(None, pr_id=1751, slug="merge-candidate-working-repos")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, slug="merge-candidate-working-repos")

    def test_branch_slug_recovered_repo_at_babysit_still_refused(self) -> None:
        """MUST-DENY: branch slug recovers a real repo, but its overlay is below full.

        The recovery succeeds (the recovered ``owner/repo`` maps to ``t3-teatree``),
        but the overlay stands at babysit — fail-closed: the carve-out fires only
        for a genuinely-full overlay, so the per-PR human authoriser stays mandatory.
        This is the no-silent-widening guard: recovery never lowers the floor.
        """
        clear = _substrate_clear(None, pr_id=1752, slug="merge-candidate-working-repos")
        with _overlay_autonomy("t3-teatree", "babysit"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, slug="souliane/teatree")

    def test_branch_slug_recovered_repo_maps_to_no_overlay_refused(self) -> None:
        """MUST-DENY: a branch slug whose recovered repo maps to no overlay fails closed."""
        clear = _substrate_clear(None, pr_id=1753, slug="merge-candidate-working-repos")
        with _overlay_autonomy("t3-teatree", "full"), pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, slug="unknown-owner/unknown-repo")


# A generic SECOND tooling repo the bundled overlay owns alongside its own repo.
# The bundled overlay (``t3-teatree``) can govern more than one repo; this stands
# in for any such co-owned repo without naming a private downstream project.
_OWNED_TOOLING_REPO = "tooling-org/tooling-extra"
# A repo owned by NO registered (full) overlay in the test environment.
_FOREIGN_REPO = "foreign-org/foreign-product"


@contextmanager
def _teatree_owns(*repo_slugs: str) -> Generator[None]:
    """Make the bundled ``t3-teatree`` overlay own *repo_slugs* (workspace repos).

    A second repo the bundled overlay governs is declared in its
    ``workspace_repos``; the empty test config leaves it on the bundled default,
    so the test pins the ownership explicitly.
    """
    from teatree.core.overlay_loader import get_all_overlays

    teatree_overlay = get_all_overlays()["t3-teatree"]
    with patch.object(type(teatree_overlay), "get_workspace_repos", return_value=list(repo_slugs)):
        yield


class TestMergeGateResolvesOverlayByRepoIdentity(TestCase):
    """The merge-approval gate resolves by REPO IDENTITY, not the stored ticket overlay.

    A repo's OWNING overlay (the overlay whose ``workspace_repos`` declare it)
    decides the merge-approval gate. An overlay at ``autonomy = full`` merges its
    repos with no per-PR human sign-off; a below-full overlay keeps the sign-off
    mandatory. The name-collision trap: two overlays can carry similar names
    while owning disjoint repo sets, so the overlay TOKEN a ticket carries is not
    a reliable gate key — the repo's owner is.

    The bug this pins: a substrate CLEAR for a PR on a repo a ``full`` overlay
    owns, whose ticket was MIS-STAMPED with a *different* overlay token (the
    typed/active overlay at ticket creation, not the repo's owner), resolved its
    autonomy against the stamped token (below full) and refused the merge — even
    though the repo's owning overlay merges it freely. The resolver must let the
    repo's OWNING overlay (``infer_overlay_for_url``) win over the stored token.
    """

    def test_owned_repo_resolves_to_owning_overlay_despite_mis_stamped_ticket(self) -> None:
        """Repo identity wins over a mis-stamped ``ticket.overlay``.

        RED before the fix: ``_resolve_clear_overlay_name`` returned the stored
        ``ticket.overlay`` (a foreign token) first, so a PR on a repo the
        bundled overlay owns resolved to the foreign overlay instead.
        """
        from teatree.core.merge.authorization import _resolve_clear_overlay_name

        ticket = Ticket.objects.create(
            overlay="some-other-overlay",  # mis-stamped: not the repo's owner
            issue_url=f"https://gitlab.com/{_OWNED_TOOLING_REPO}/-/merge_requests/5",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        clear = _substrate_clear(ticket, pr_id=5, slug=_OWNED_TOOLING_REPO)
        with _teatree_owns("souliane/teatree", _OWNED_TOOLING_REPO):
            resolved = _resolve_clear_overlay_name(clear, resolved_slug=_OWNED_TOOLING_REPO)
        assert resolved == "t3-teatree"

    def test_owned_repo_substrate_pr_is_still_held(self) -> None:
        """A SUBSTRATE PR on a repo the full overlay owns is STILL held (ping-and-hold).

        Repo identity resolves to the ``full`` overlay, but substrate is held for
        the owner regardless — the standing grant excludes substrate.
        """
        ticket = Ticket.objects.create(
            overlay="some-other-overlay",
            issue_url=f"https://gitlab.com/{_OWNED_TOOLING_REPO}/-/merge_requests/6",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        clear = _substrate_clear(ticket, pr_id=6, slug=_OWNED_TOOLING_REPO)
        with (
            _teatree_owns("souliane/teatree", _OWNED_TOOLING_REPO),
            _overlay_autonomy("t3-teatree", "full"),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear, slug=_OWNED_TOOLING_REPO)


class TestRequireHumanApprovalFalseStandingGrantNonSubstrate(_WithTheAdminWhoAuthorizes):
    """#2666: ``require_human_approval_to_merge = false`` is the SAME standing grant as ``autonomy = full``.

    The standing grant (``autonomy = full`` OR ``require_human_approval_to_merge =
    false`` on a non-collaborative tier) removes the per-PR human sign-off for
    NON-substrate changes — proven here with a ``logic`` CLEAR. SUBSTRATE is
    excluded from the standing grant entirely (held for the owner, ping-and-hold),
    pinned by ``test_require_false_substrate_is_still_held`` below.

    The quality/safety floor (independent cold-review, reviewed-SHA bind,
    CI-green, not-draft, maker≠checker) is never relaxed by this — only the
    per-PR human sign-off is what the standing grant removes.
    """

    def test_explicit_require_false_at_babysit_signs_off_non_substrate(self) -> None:
        """MUST-ALLOW: babysit + require_human_approval_to_merge=false signs off a NON-substrate CLEAR.

        RED before the #2666 fix: the standing-grant check keyed solely on
        ``autonomy = full``, so an explicit ``require_human_approval_to_merge =
        false`` at the default ``babysit`` tier was ignored.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2660, blast_class=MergeClear.BlastClass.LOGIC)
        with _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=False):
            precheck = _assert_preconditions(clear)
        assert precheck is not None

    def test_explicit_require_false_at_babysit_merges_non_substrate_end_to_end(self) -> None:
        """MUST-ALLOW end-to-end: the keystone merge advances the FSM for a NON-substrate CLEAR."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2661, blast_class=MergeClear.BlastClass.LOGIC)
        with (
            _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=False),
            _forge_serves(_merge_stub()),
        ):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "merge", str(clear.pk), loop_identity="merge-loop"),
            )
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"]
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None

    def test_require_false_substrate_is_still_held(self) -> None:
        """MUST-DENY: require_human_approval_to_merge=false does NOT sign off a SUBSTRATE CLEAR.

        Substrate is excluded from the standing grant entirely — even with the
        owner's explicit ``require_human_approval_to_merge = false`` it is held for
        the owner (ping-and-hold).
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2666)
        with (
            _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=False),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_default_require_true_at_babysit_still_refused(self) -> None:
        """MUST-DENY: babysit + require_human_approval_to_merge=true keeps the per-PR sign-off.

        The default posture (the owner has NOT declared a standing grant) keeps
        the substrate sign-off mandatory — the anti-vacuity twin of the
        must-ALLOW above.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2662)
        with (
            _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=True),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_notify_tier_with_require_false_still_refused(self) -> None:
        """MUST-DENY: the notify collaborative tier keeps the per-PR human authoriser mandatory.

        ``notify`` also collapses ``require_human_approval_to_merge`` to false,
        but a notify-tier MR merges only after a colleague approval, so its
        substrate CLEAR is NOT a self-owned standing grant — the per-PR human
        authoriser stays mandatory. This guards against reading the collapsed
        ``require_human_approval_to_merge = false`` as an owner statement when it
        is merely a tier side effect of the collaborative tier.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2663)
        with (
            _overlay_autonomy("t3-teatree", "notify"),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_require_false_does_not_relax_maker_checker_floor(self) -> None:
        """MUST-DENY: require=false + reviewer==maker still refuses — the maker≠checker floor holds."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2664, reviewer_identity="coding-agent")
        with (
            _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=False),
            pytest.raises(MergePreconditionError, match=r"non-reviewer role|independent cold reviewer"),
        ):
            _assert_preconditions(clear)

    def test_require_false_does_not_relax_sha_bind_floor(self) -> None:
        """MUST-DENY: a human-authorized substrate clear with head moved still refuses — SHA bind holds.

        The SHA-bind floor runs after the substrate sign-off, so it is exercised
        with the per-CLEAR human authoriser present (substrate holds first
        otherwise); the bind still fails closed on a moved head.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=2665, reviewed_sha="d" * 40, human_authorizer="gitlab:casey")
        with (
            _overlay_standing_signoff("t3-teatree", autonomy="babysit", require_human_approval_to_merge=False),
            pytest.raises(MergePreconditionError, match="head moved"),
        ):
            _assert_preconditions(clear, human_authorized="gitlab:casey")


class TestClearCanonicalizesVerdictSlug(TestCase):
    """A bare/workstream CLEAR slug records the by-product verdict where the gate looks it up."""

    def test_bare_slug_clear_records_verdict_under_resolved_owner_repo(self) -> None:
        """`ticket clear` with a bare repo slug keys its verdict under ``resolve_pr_repo_slug``.

        Pre-fix the verdict was recorded under the raw ``clear.slug`` ("teatree"),
        but ``assert_review_verdict_gate`` looks it up under
        ``resolve_pr_repo_slug(clear)`` ("teatree") — so a bare slug was
        silently unmergeable ("no recorded merge_safe ReviewVerdict at the live
        head") even though the independent cold review WAS recorded.
        """
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/souliane/teatree/-/issues/859",
        )
        with _forge_serves(_merge_stub()):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "859",
                    "teatree",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="docs",
                    ticket_id=int(ticket.pk),
                ),
            )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.slug == "teatree"

        resolved = resolve_pr_repo_slug(clear)
        assert resolved == "souliane/teatree"

        verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
        assert verdict.slug == resolved

        assert_review_verdict_gate(slug=resolved, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)

    def test_qualified_slug_clear_records_verdict_unchanged(self) -> None:
        """An already-qualified ``owner/repo`` clear keys the verdict identically — no behaviour change."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "860",
                "souliane/teatree",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            ),
        )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
        assert verdict.slug == "souliane/teatree"
        assert resolve_pr_repo_slug(clear) == "souliane/teatree"
        assert_review_verdict_gate(slug=verdict.slug, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)

    def test_whitespace_padded_slug_keys_verdict_where_merge_gate_resolves(self) -> None:
        """Whitespace must not flip ``_looks_like_owner_repo`` and split the verdict key.

        Record-time resolution keys off the request slug; the merge gate keys off
        the persisted ``clear.slug`` (which ``issue()`` stores stripped). A padded
        branch-name slug (``  fix/clear-slug  ``) momentarily passes the
        ``owner/repo`` structural check while padded, so record-time would key the
        verdict under the raw branch name — where the gate, resolving the stripped
        slug to the ticket's repo, never queries. Stripping at request construction
        keeps both sides on the identical normalized ``teatree``.
        """
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/souliane/teatree/-/issues/859",
        )
        with _forge_serves(_merge_stub()):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "859",
                    "  fix/clear-slug  ",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="docs",
                    ticket_id=int(ticket.pk),
                ),
            )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.slug == "fix/clear-slug"

        resolved = resolve_pr_repo_slug(clear)
        assert resolved == "souliane/teatree"

        verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
        assert verdict.slug == resolved
        assert_review_verdict_gate(slug=resolved, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)

    def test_whitespace_padded_qualified_slug_records_verdict_unchanged(self) -> None:
        """An already-qualified slug with surrounding whitespace records identically — no behaviour change."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "860",
                "  souliane/teatree  ",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="docs",
                ticket_id=int(ticket.pk),
            ),
        )
        assert result["issued"]
        clear = MergeClear.objects.get(pk=result["clear_id"])
        assert clear.slug == "souliane/teatree"
        verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
        assert verdict.slug == "souliane/teatree"
        assert resolve_pr_repo_slug(clear) == "souliane/teatree"
        assert_review_verdict_gate(slug=verdict.slug, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)


class TestClearResolvesVerdictSlugBeforeIssuing(TestCase):
    """The verdict owner/repo is resolved BEFORE issuing — a resolution failure never orphans a CLEAR.

    ``resolve_pr_repo_slug`` raises ``MergePreconditionError`` in a degenerate
    environment (a workstream slug + no ticket ``issue_url`` + no resolvable clone
    ``origin``). Resolving it AFTER ``MergeClear.issue()`` persisted the row left an
    already-issued CLEAR orphaned behind a traceback; resolving up-front fails
    cleanly with nothing persisted, while the happy path is byte-identical.
    """

    def test_unresolvable_slug_refuses_before_issuing_and_persists_nothing(self) -> None:
        """No owner/repo resolvable → clean refusal, NO orphaned CLEAR, NO verdict row."""
        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value=""):
            error = _refused_clear(
                "159",
                "merge-candidate-working-repos",
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
            )
        assert "could not resolve" in error.lower()
        assert MergeClear.objects.count() == 0
        assert ReviewVerdict.objects.count() == 0

    def test_clone_origin_fallback_still_issues_and_records_verdict(self) -> None:
        """The happy twin: a resolvable clone origin issues the CLEAR and records the verdict under it."""
        with (
            patch(
                "teatree.core.merge.pr_slug_resolution._project_repo_slug",
                return_value="souliane/teatree",
            ),
            _forge_serves(_merge_stub()),
        ):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "160",
                    "merge-candidate-working-repos",
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    gh_verify_result="green",
                    blast_class="logic",
                ),
            )
            assert result["issued"]
            clear = MergeClear.objects.get(pk=result["clear_id"])
            verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
            assert verdict.slug == "souliane/teatree"
            # Inside the patch: the CLEAR's slug is a WORKSTREAM slug, so this
            # re-resolution takes fallback (3) — the live clone origin — exactly
            # like the issuance above. Asserted outside, it reads the developer's
            # real `origin` and only passes in a clone of teatree itself.
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"
        assert_review_verdict_gate(slug=verdict.slug, pr_id=clear.pr_id, head_sha=clear.reviewed_sha)


# The owner id the headless loop presents as the standing substrate delegation.
_DELEGATE = "owner:standing"


@contextmanager
def _overlay_standing_delegation(overlay: str, *, authorized_by: str) -> Generator[None]:
    """Record ``overlay``'s standing substrate auto-merge grant; deleting it revokes the authorization."""
    grant = record_substrate_auto_merge_grant(overlay, authorized_by)
    try:
        yield
    finally:
        grant.delete()


class TestSubstrateStandingDelegationGrant(_WithTheAdminWhoAuthorizes):
    """The owner's recorded substrate auto-merge grant is the standing substrate delegation.

    With no grant (the default) invariant 4 holds verbatim — a substrate CLEAR is
    HELD for the owner and never auto-merged, even when a ``--human-authorized`` id
    is presented (the presented flag alone can never unlock substrate). A grant
    naming the overlay lets CLI, MCP and sweep merges resolve it at merge time without
    a flag. The keystone merges a substrate PR that passes EVERY gate — the merge is
    audited as grant-sourced (``MergeAudit.standing_delegation_by``), distinct from
    a per-PR recorded human approval. The delegation NEVER weakens a gate: green
    required checks, recorded merge_safe verdict, SHA-bind, not-draft, and
    maker≠checker all still refuse a grant-delegated substrate merge.
    """

    def test_no_grant_substrate_still_held(self) -> None:
        """MUST-DENY (a): with no grant recorded, a loop substrate merge is held — byte-identical."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34130)
        with pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_no_grant_presented_id_still_held(self) -> None:
        """MUST-DENY (a): the presented ``--human-authorized`` id alone can never unlock substrate.

        With no grant and no recorded per-CLEAR ``human_authorizer``, presenting an
        arbitrary id is refused — the grant is the authorization, and none exists. This
        pins that the standing-delegation code path adds NO CLI bypass without a grant.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34131)
        with pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear, human_authorized=_DELEGATE)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_grant_passes_preconditions(self) -> None:
        """MUST-ALLOW: the recorded grant passes the substrate gate without a flag."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34132)
        with _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE):
            precheck = _assert_preconditions(clear)
        # The precheck stamps the grant's owner for the audit trail.
        assert getattr(precheck, "standing_delegation_by", None) == _DELEGATE

    def test_the_grant_merges_end_to_end_and_audits(self) -> None:
        self._merge_with_standing_delegation(via_mcp=False)

    def test_the_grant_merges_through_mcp_and_audits(self) -> None:
        self._merge_with_standing_delegation(via_mcp=True)

    def _merge_with_standing_delegation(self, *, via_mcp: bool) -> None:
        """MUST-ALLOW (b) end-to-end: a substrate CLEAR with NO recorded human_authorizer auto-merges.

        The recorded grant is the authorization; the keystone merges through the same
        SHA-bound, audited transition and records ``standing_delegation_by`` so the
        merge is distinguishable from a per-CLEAR human approval. The consumed
        CLEAR records the grant's owner and standing delegation source.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=34133,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            _forge_serves(_merge_stub()),
        ):
            if via_mcp:
                result = async_to_sync(_pr_merge)(int(clear.pk))
            else:
                result = cast("dict[str, object]", call_command("ticket", "merge", str(clear.pk)))
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"] is True
        assert result["standing_delegation_by"] == _DELEGATE
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert clear.human_authorizer == _DELEGATE
        assert clear.delegation == "standing:substrate_auto_merge"
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.standing_delegation_by == _DELEGATE
        assert audit.expedited_by == ""

    def test_grant_recorded_but_presented_id_mismatch_still_held(self) -> None:
        """MUST-DENY: a presented id that does NOT equal the grant's owner is held (scoped to the id)."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34134)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear, human_authorized="someone-else")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_grant_no_merge_safe_verdict_refused_end_to_end(self) -> None:
        """MUST-DENY (d): the delegation NEVER waives the recorded merge_safe verdict gate.

        A substrate CLEAR with NO seeded ``merge_safe`` ReviewVerdict at the head is
        refused end-to-end even with the grant recorded and its owner presented — the
        verdict gate fires in ``execute_bound_merge`` regardless.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=34135,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            _forge_serves(_merge_stub()),
        ):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "merge", str(clear.pk), loop_identity="merge-loop", human_authorized=_DELEGATE),
            )
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert result["merged"] is False
        assert result["escalated"] is True
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None
        assert not MergeAudit.objects.filter(clear=clear).exists()

    def test_grant_does_not_relax_ci_green_floor(self) -> None:
        """MUST-DENY (c): a FAILED recorded verdict still refuses under the delegation — CI floor intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34136, gh_verify_result=MergeClear.VerifyResult.FAILED)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            pytest.raises(MergePreconditionError, match="FAILED required check"),
        ):
            _assert_preconditions(clear, human_authorized=_DELEGATE)

    def test_grant_does_not_relax_sha_bind_floor(self) -> None:
        """MUST-DENY (c): a head moved off ``reviewed_sha`` still refuses under the delegation — SHA bind intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34137, reviewed_sha="d" * 40)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            pytest.raises(MergePreconditionError, match="head moved"),
        ):
            _assert_preconditions(clear, human_authorized=_DELEGATE)

    def test_grant_does_not_relax_not_draft_floor(self) -> None:
        """MUST-DENY (c): a draft PR still refuses under the delegation — the not-draft floor is intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34138)

        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            _forge_serves(_merge_stub(draft=True)),
            pytest.raises(MergePreconditionError, match="draft"),
        ):
            assert_merge_preconditions(
                clear=clear,
                executing_loop_identity="merge-loop",
                ref=PrRef(slug=clear.slug, pr_id=clear.pr_id),
                human_authorized=_DELEGATE,
            )

    def test_grant_does_not_relax_maker_checker_floor(self) -> None:
        """MUST-DENY (c): reviewer==maker still refuses under the delegation — maker≠checker intact."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _substrate_clear(ticket, pr_id=34139, reviewer_identity="coding-agent")
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            pytest.raises(MergePreconditionError, match=r"non-reviewer role|independent cold reviewer"),
        ):
            _assert_preconditions(clear, human_authorized=_DELEGATE)

    def test_delegation_scoped_by_repo_identity_does_not_leak(self) -> None:
        """MUST-DENY: the delegation on overlay A never authorizes a substrate PR on a foreign repo.

        The grant is read against the CLEAR's OWNING overlay (repo identity), so a
        ``t3-teatree`` grant never leaks onto a repo it does not own.
        """
        ticket = Ticket.objects.create(overlay="t3-client", state=Ticket.State.REVIEW_REQUESTED)
        clear = _substrate_clear(ticket, pr_id=34140, slug="other-owner/other-repo")
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE),
            pytest.raises(MergePreconditionError, match="substrate"),
        ):
            _assert_preconditions(clear, human_authorized=_DELEGATE, slug="other-owner/other-repo")

    def test_revoking_delegation_holds_an_existing_clear(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)
        clear = _substrate_clear(ticket, pr_id=34141)
        with _overlay_standing_delegation("t3-teatree", authorized_by=_DELEGATE):
            assert _assert_preconditions(clear).standing_delegation_by == _DELEGATE

        with pytest.raises(MergePreconditionError, match="substrate"):
            _assert_preconditions(clear)
        clear.refresh_from_db()
        assert clear.consumed_at is None
        assert clear.human_authorizer == ""

    def test_recorded_human_authorizer_not_audited_as_standing_delegation(self) -> None:
        """A per-PR recorded ``human_authorizer`` merge is audited as interactive, NOT grant-sourced.

        Even with the standing grant ALSO recorded for the same owner, a CLEAR carrying a
        recorded ``human_authorizer`` matching the presented id is the interactive
        per-PR path — ``standing_delegation_by`` stays empty so the two remain
        distinguishable on the audit.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=34141,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
            human_authorizer="gitlab:casey",
        )
        record_merge_prerequisites_for_test(ticket, _SHA)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        with (
            _overlay_standing_delegation("t3-teatree", authorized_by="gitlab:casey"),
            _forge_serves(_merge_stub()),
        ):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket", "merge", str(clear.pk), loop_identity="merge-loop", human_authorized="gitlab:casey"
                ),
            )
        assert result["merged"] is True
        assert "standing_delegation_by" not in result
        audit = MergeAudit.objects.get(clear=clear)
        assert audit.standing_delegation_by == ""
