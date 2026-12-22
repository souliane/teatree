"""A person's recorded e2e bypass counts wherever the e2e run is scheduled or required, and only at its exact head.

A row counts for its own ticket at the head it was recorded for. The two sites that run before the ship gate count a row
the gate has not used yet; the two that run after it also count the row it used. With no such row every site behaves as
before: the e2e task is still scheduled and the review request still waits.
The second half pins which head a multi-repo ticket's testing, self-review proof and bypass bind to: the head of the
repo its merge request lives in, matched on the full repo path, and no head at all when that repo cannot be told.
"""

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.core.gates.anti_vacuity_gate import recorded_attestation
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import (
    E2EBypassApproval,
    E2eMandatoryRun,
    PullRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.ticket_e2e_heads import e2e_bypass_recorded
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY, head_moved_since_testing
from teatree.core.models.ticket_worktree_checks import delivery_head_sha, mr_worktree_path
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
CLIENT_ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/86"
MR_URL = f"https://gitlab.com/{CLIENT}/-/merge_requests/9001"
NOTE = f"{MR_URL}#note_5001"
VISIBLE = "libs/feature/src/lib/page.ts"
SPEC = "e2e/specs/specs/page.spec.ts"
PASSED_TESTS = {"tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}
REASON = "the owner decided to skip the e2e run for this ticket"
APPROVER = "a.reviewer"
OTHER_HEAD = "e" * 40


def _checkout(root: Path, changed: str) -> GitForge:
    forge = GitForge(root)
    forge.commit({"README.txt": "base"})
    forge.checkout("feature", new=True)
    forge.commit({changed: "changed", **({SPEC: "spec"} if changed.endswith(".ts") else {})})
    forge._git("config", "teatree.targetBranch", "refs/heads/main")
    return forge


def _worktree(ticket: Ticket, repo: str, forge: GitForge) -> None:
    Worktree.objects.create(
        overlay="t3-teatree", ticket=ticket, repo_path=repo, branch="feature", extra={"worktree_path": str(forge.root)}
    )


def _ticket(tmp_path: Path, name: str = "checkout", issue_url: str = CLIENT_ISSUE) -> tuple[Ticket, GitForge]:
    forge = _checkout(tmp_path / name, VISIBLE)
    ticket = planned_ticket(Ticket.State.CODED)
    ticket.issue_url = issue_url
    ticket.save()
    _worktree(ticket, "example-client", forge)
    request = _live_mr(ticket)
    publish_e2e_checkout(request.url, str(forge.root))
    return ticket, forge


def _live_mr(ticket: Ticket) -> PullRequest:
    number = 9000 + int(ticket.pk)
    return PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{CLIENT}/-/merge_requests/{number}",
        repo=CLIENT,
        iid=str(number),
    )


def _bypass(ticket: Ticket, head: str) -> E2EBypassApproval:
    ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": REASON}})
    return E2EBypassApproval.record(ticket=ticket, head_sha=head, approver_id=APPROVER)


def _finish(ticket: Ticket, phase: str, result: dict[str, object]) -> Task:
    task = ticket.tasks.filter(phase=phase, status=Task.Status.PENDING).first() or Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
    )
    task.claim(claimed_by="loop")
    TaskAttempt.objects.create(task=task, exit_code=0, result=result)
    task.complete()
    ticket.refresh_from_db()
    return task


def _pending(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.filter(status=Task.Status.PENDING).values_list("phase", flat=True))


@pytest.mark.django_db
class TestARecordedBypassIsHonouredAtEveryCallSite:
    def test_testing_routes_to_the_self_review_when_a_bypass_is_recorded_at_the_head(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)

        _finish(ticket, "testing", PASSED_TESTS)

        assert _pending(ticket) == ["reviewing"]

    def test_an_opened_mr_with_a_bypass_at_its_head_gets_no_e2e_task(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)

        assert ticket.schedule_e2e_after_ship() is None
        assert _pending(ticket) == []

    def test_a_finished_e2e_task_without_a_run_goes_on_to_the_self_review_under_a_bypass(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _finish(ticket, "testing", PASSED_TESTS)
        _bypass(ticket, forge.head)

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["reviewing"]

    def test_the_review_request_passes_with_a_bypass_the_ship_gate_already_used(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)
        assert E2EBypassApproval.consume(ticket, forge.head) is not None
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        check_e2e_before_review(ticket)

    def test_a_red_run_still_gets_its_repair_under_a_bypass(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _finish(ticket, "testing", PASSED_TESTS)
        _bypass(ticket, forge.head)
        E2eMandatoryRun.record(ticket=ticket, head_sha=forge.head, spec=SPEC, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e"]


@pytest.mark.django_db
class TestOnlyARowForThisTicketAtItsExactHeadCounts:
    def test_without_a_row_every_site_still_requires_the_e2e_run(self, tmp_path: Path) -> None:
        ticket, _forge = _ticket(tmp_path)
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": REASON}, E2E_EVIDENCE_PENDING_KEY: True})

        assert ticket.schedule_after_testing().phase == "e2e"
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(ticket)

    def test_a_row_at_another_head_does_not_count(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, OTHER_HEAD)
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        task = ticket.schedule_after_testing()
        assert task is not None
        assert task.phase == "e2e"
        assert ticket.schedule_e2e_after_ship() is None
        assert ticket.e2e_task_at(forge.head) == task
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(ticket)

    def test_a_row_for_another_ticket_at_the_same_head_does_not_count(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        other, _other_forge = _ticket(tmp_path, "other", issue_url=f"https://gitlab.com/{CLIENT}/-/work_items/113")
        _bypass(other, forge.head)
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": REASON}, E2E_EVIDENCE_PENDING_KEY: True})

        assert ticket.schedule_after_testing().phase == "e2e"
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(ticket)

    def test_a_row_without_the_overlays_consent_does_not_count(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)
        ticket.merge_extra(pop_keys=["dod_e2e_override"])

        assert ticket.schedule_after_testing().phase == "e2e"


@pytest.mark.django_db
class TestAMultiRepoTicketBindsItsProofToTheHeadOfTheRepoItsMrLivesIn:
    def _two_repo_ticket(self, tmp_path: Path) -> tuple[Ticket, GitForge, GitForge]:
        backend = _checkout(tmp_path / "backend", "docs/api-notes.md")
        frontend = _checkout(tmp_path / "frontend", VISIBLE)
        ticket = planned_ticket(Ticket.State.CODED)
        ticket.issue_url = CLIENT_ISSUE
        ticket.save()
        _worktree(ticket, "example-product", backend)
        _worktree(ticket, "example-client", frontend)
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=MR_URL, repo=CLIENT, iid="9001")
        publish_e2e_checkout(MR_URL, str(frontend.root))
        return ticket, backend, frontend

    def test_testing_records_the_head_of_the_mr_repo_and_does_not_read_it_as_moved(self, tmp_path: Path) -> None:
        ticket, backend, frontend = self._two_repo_ticket(tmp_path)

        _finish(ticket, "testing", PASSED_TESTS)

        assert ticket.extra[TESTED_HEAD_KEY] == frontend.head != backend.head
        assert head_moved_since_testing(ticket) is False

    def test_the_self_review_proof_binds_to_the_head_of_the_mr_repo(self, tmp_path: Path) -> None:
        ticket, backend, frontend = self._two_repo_ticket(tmp_path)
        ticket.state = Ticket.State.TESTED
        ticket.save()

        assert _own_review(ticket, frontend.head, live_head=frontend.head).error == ""

        ticket.refresh_from_db()
        assert recorded_attestation(ticket, frontend.head)["head_sha"] == frontend.head != backend.head

    def test_control_a_self_review_of_the_other_repos_head_records_no_proof(self, tmp_path: Path) -> None:
        ticket, backend, frontend = self._two_repo_ticket(tmp_path)
        ticket.state = Ticket.State.TESTED
        ticket.save()

        assert _own_review(ticket, backend.head, live_head=frontend.head).error != ""

        ticket.refresh_from_db()
        assert "anti_vacuity_attestation" not in ticket.extra


def _own_review(ticket: Ticket, reviewed: str, *, live_head: str) -> TaskAttempt:
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="reviewing"), phase="reviewing"
    )
    task.claim(claimed_by="loop")
    result = {
        "summary": "Own review of the merge request branch at its head.",
        "review_verdict": {"verdict": "merge_safe", "reviewed_sha": reviewed, "findings": []},
        "review_context": {"work_item": CLIENT_ISSUE, "documents": ["spec.md"], "analysis": "matches the ticket"},
        "anti_vacuity": {"ac_coverage": "AC covered", "proven_tests": [], "no_new_tests": True},
    }
    with patch.object(CodeHostQuery, "live_head_read", return_value=LiveHeadRead(sha=live_head, unreadable=False)):
        return record_result_envelope(task, result, phase="reviewing", usage=AttemptUsage(tool_calls=3))


def _use_in_the_ship_gate(ticket: Ticket, forge: GitForge) -> None:
    """Run the gate `pr create` runs before it opens the MR: it consumes the recorded row."""
    assert evaluate_e2e_mandatory(ticket, read_head=lambda: forge.head, read_diff=lambda: [VISIBLE]) == ""
    assert E2EBypassApproval.objects.get(ticket=ticket, head_sha=forge.head).consumed_at is not None


@pytest.mark.django_db
class TestAUsedRowCountsOnlyWhereTheShipGateHasAlreadyRun:
    """`pr create` runs the ship gate, which uses the row, and only then `ticket.ship()` and the review request."""

    def test_the_ship_that_follows_the_gate_queues_no_e2e_task_for_the_row_the_gate_used(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)

        _use_in_the_ship_gate(ticket, forge)

        assert ticket.schedule_e2e_after_ship() is None
        assert _pending(ticket) == []

    def test_the_review_request_passes_for_the_row_the_gate_used(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)
        _use_in_the_ship_gate(ticket, forge)
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        check_e2e_before_review(ticket)

    def test_a_used_row_does_not_route_testing_past_the_e2e_run(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)
        _use_in_the_ship_gate(ticket, forge)

        assert ticket.schedule_after_testing().phase == "e2e"

    def test_a_used_row_does_not_carry_a_finished_e2e_task_on_to_the_self_review(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _finish(ticket, "testing", PASSED_TESTS)
        _bypass(ticket, forge.head)
        _use_in_the_ship_gate(ticket, forge)

        _finish(ticket, "e2e", {})

        assert "reviewing" not in _pending(ticket)

    def test_a_used_row_counts_at_no_other_head(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        _bypass(ticket, forge.head)
        _use_in_the_ship_gate(ticket, forge)
        forge.commit({"libs/feature/src/lib/more.ts": "more"})
        publish_e2e_checkout(ticket.pull_requests.get().url, str(forge.root))
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        assert ticket.schedule_e2e_after_ship() is not None
        with pytest.raises(DodLocalE2EError, match="Refusing the review request"):
            check_e2e_before_review(ticket)

    def test_a_used_row_of_another_ticket_at_the_same_head_counts_nowhere(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)
        other, _other_forge = _ticket(tmp_path, "other", issue_url=f"https://gitlab.com/{CLIENT}/-/work_items/113")
        _bypass(other, forge.head)
        assert E2EBypassApproval.consume(other, forge.head) is not None
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": REASON}, E2E_EVIDENCE_PENDING_KEY: True})

        assert ticket.schedule_e2e_after_ship() is not None
        with pytest.raises(DodLocalE2EError, match="Refusing the review request"):
            check_e2e_before_review(ticket)


def _after_testing(ticket: Ticket) -> bool:
    return ticket.schedule_after_testing().phase == "reviewing"


def _after_ship(ticket: Ticket) -> bool:
    return ticket.schedule_e2e_after_ship() is None


def _e2e_advance(ticket: Ticket) -> bool:
    _finish(ticket, "e2e", {})
    return "reviewing" in _pending(ticket)


def _review_request(ticket: Ticket) -> bool:
    try:
        check_e2e_before_review(ticket)
    except DodLocalE2EError:
        return False
    return True


#: Each site is its set-up, which runs before any row exists, and the call that says whether it honoured a bypass.
SITES = {
    "schedule_after_testing": (lambda ticket: None, _after_testing),
    "schedule_e2e_after_ship": (lambda ticket: None, _after_ship),
    "advance_e2e_ticket": (lambda ticket: _finish(ticket, "testing", PASSED_TESTS), _e2e_advance),
    "check_e2e_before_review": (lambda ticket: None, _review_request),
}
#: What was recorded, and whether a site may honour it. Only the first is a row of this ticket at its head.
ROWS = {
    "row_at_the_head": True,
    "no_row": False,
    "row_at_another_head": False,
    "row_for_another_ticket": False,
    "overlay_withdrew_consent": False,
}
WITHDRAWN = "teatree.seam_default.review_facet._DefaultReviewHooks.e2e_bypass_allowed_for"


class TestE2eBypassHonouredAtEveryCallSite:
    @pytest.mark.django_db
    @pytest.mark.parametrize("site", list(SITES))
    @pytest.mark.parametrize("row", list(ROWS))
    def test_every_site_honours_only_a_row_of_this_ticket_at_its_head_that_the_overlay_still_accepts(
        self, tmp_path: Path, site: str, row: str
    ) -> None:
        ticket, forge = _ticket(tmp_path)
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": REASON}, E2E_EVIDENCE_PENDING_KEY: True})
        prepare, act = SITES[site]
        prepare(ticket)
        if row in {"row_at_the_head", "overlay_withdrew_consent"}:
            _bypass(ticket, forge.head)
        elif row == "row_at_another_head":
            _bypass(ticket, OTHER_HEAD)
        elif row == "row_for_another_ticket":
            other, _other_forge = _ticket(tmp_path, "other", issue_url=f"https://gitlab.com/{CLIENT}/-/work_items/113")
            _bypass(other, forge.head)
        consent = patch(WITHDRAWN, return_value=False) if row == "overlay_withdrew_consent" else nullcontext()
        with consent:
            assert e2e_bypass_recorded(ticket) is ROWS[row]
            assert act(ticket) is ROWS[row]


def _mr_ticket(
    tmp_path: Path, checkouts: dict[str, str], mrs: tuple[str, ...], *, merged: tuple[str, ...] = ()
) -> tuple[Ticket, dict[str, GitForge]]:
    """A ticket with one checkout per repo in *checkouts* (repo -> the file its branch changes), open MRs in *mrs*."""
    ticket = planned_ticket(Ticket.State.CODED)
    ticket.issue_url = CLIENT_ISSUE
    ticket.save()
    forges: dict[str, GitForge] = {}
    for number, (repo, changed) in enumerate(checkouts.items()):
        forges[repo] = _checkout(tmp_path / f"checkout-{number}", changed)
        _worktree(ticket, repo, forges[repo])
    for number, repo in enumerate((*mrs, *merged)):
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{repo}/-/merge_requests/{9001 + number}",
            repo=repo,
            iid=str(9001 + number),
            state=PullRequest.State.MERGED if repo in merged else PullRequest.State.OPEN,
        )
    return ticket, forges


@pytest.mark.django_db
class TestTheCheckoutIsTheOneOfTheRepoTheMrLivesInOrThereIsNone:
    def test_a_branch_of_a_repo_with_the_same_name_in_another_namespace_is_not_the_mr_checkout(
        self, tmp_path: Path
    ) -> None:
        ticket, _forges = _mr_ticket(tmp_path, {"group-a/service": "a.txt"}, mrs=("group-b/service",))

        assert mr_worktree_path(ticket) == ""
        assert delivery_head_sha(ticket) == ""

    def test_the_checkout_is_matched_on_namespace_and_name(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(
            tmp_path, {"group-a/service": "a.txt", "group-b/service": "b.txt"}, mrs=("group-b/service",)
        )

        assert mr_worktree_path(ticket) == str(forges["group-b/service"].root)
        assert delivery_head_sha(ticket) == forges["group-b/service"].head

    def test_a_bare_repo_name_without_a_project_path_stands_for_the_repo_of_that_name(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(tmp_path, {"service": "a.txt"}, mrs=("group-b/service",))

        assert mr_worktree_path(ticket) == str(forges["service"].root)
        assert delivery_head_sha(ticket) == forges["service"].head

        _finish(ticket, "testing", PASSED_TESTS)

        assert ticket.extra[TESTED_HEAD_KEY] == forges["service"].head

    def test_a_bare_repo_name_without_a_project_path_is_not_the_checkout_of_another_repo(self, tmp_path: Path) -> None:
        ticket, _forges = _mr_ticket(tmp_path, {"service": "a.txt"}, mrs=("group-b/other",))

        assert mr_worktree_path(ticket) == ""
        assert delivery_head_sha(ticket) == ""

    def test_an_mr_in_each_of_two_repos_leaves_no_head_to_pick(self, tmp_path: Path) -> None:
        ticket, _forges = _mr_ticket(
            tmp_path,
            {"group-a/service": "a.txt", "group-b/service": "b.txt"},
            mrs=("group-a/service", "group-b/service"),
        )

        assert mr_worktree_path(ticket) == ""
        assert delivery_head_sha(ticket) == ""

    def test_testing_records_no_head_when_the_mrs_live_in_several_repos(self, tmp_path: Path) -> None:
        ticket, _forges = _mr_ticket(
            tmp_path,
            {"example-product": "docs/api-notes.md", "example-client": VISIBLE},
            mrs=("example-group/example-product", CLIENT),
        )

        _finish(ticket, "testing", PASSED_TESTS)

        assert TESTED_HEAD_KEY not in ticket.extra
        assert head_moved_since_testing(ticket) is False

    def test_testing_records_no_head_when_the_mr_repo_has_no_checkout(self, tmp_path: Path) -> None:
        ticket, _forges = _mr_ticket(tmp_path, {"example-product": "docs/api-notes.md"}, mrs=(CLIENT,))

        _finish(ticket, "testing", PASSED_TESTS)

        assert TESTED_HEAD_KEY not in ticket.extra

    def test_a_merged_mr_in_another_repo_leaves_the_open_one_unambiguous(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(
            tmp_path,
            {"example-product": "docs/api-notes.md", "example-client": VISIBLE},
            mrs=(CLIENT,),
            merged=("example-group/example-product",),
        )

        assert mr_worktree_path(ticket) == str(forges["example-client"].root)

    def test_before_any_mr_opens_testing_records_the_head_of_the_first_checkout(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path)

        _finish(ticket, "testing", PASSED_TESTS)

        assert ticket.extra[TESTED_HEAD_KEY] == forge.head


@pytest.mark.django_db
class TestABypassCountsAtTheHeadOfAnE2eRepoOrOfTheRepoTheMrLivesIn:
    def test_a_row_at_the_head_of_a_repo_the_ticket_has_no_mr_in_does_not_count(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(tmp_path, {"example-product": "docs/api-notes.md"}, mrs=(CLIENT,))
        _bypass(ticket, forges["example-product"].head)
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        assert e2e_bypass_recorded(ticket) is False
        with pytest.raises(DodLocalE2EError, match="Refusing the review request"):
            check_e2e_before_review(ticket)

    def test_a_row_at_the_head_of_a_checkout_with_no_mr_at_all_does_not_count(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(tmp_path, {"example-product": "docs/api-notes.md"}, mrs=())
        _bypass(ticket, forges["example-product"].head)

        assert e2e_bypass_recorded(ticket) is False

    def test_a_row_at_the_head_of_the_mr_repo_counts_when_no_checkout_is_in_the_e2e_scope(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(
            tmp_path, {"example-product": "docs/api-notes.md"}, mrs=("example-group/example-product",)
        )
        _bypass(ticket, forges["example-product"].head)

        assert e2e_bypass_recorded(ticket) is True

    def test_a_row_at_the_head_of_an_e2e_repo_counts_with_the_mr_in_the_other_repo(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(
            tmp_path,
            {"example-product": "docs/api-notes.md", "example-client": VISIBLE},
            mrs=("example-group/example-product",),
        )
        _bypass(ticket, forges["example-client"].head)

        assert e2e_bypass_recorded(ticket) is True

    def test_an_mr_in_each_of_two_repos_leaves_no_head_a_row_can_count_at(self, tmp_path: Path) -> None:
        ticket, forges = _mr_ticket(
            tmp_path,
            {"group-a/service": "a.txt", "group-b/service": "b.txt"},
            mrs=("group-a/service", "group-b/service"),
        )
        _bypass(ticket, forges["group-a/service"].head)
        _bypass(ticket, forges["group-b/service"].head)

        assert e2e_bypass_recorded(ticket) is False

    def test_a_row_counts_at_the_head_of_the_namespace_the_mr_lives_in_and_not_at_its_namesake(
        self, tmp_path: Path
    ) -> None:
        ticket, forges = _mr_ticket(
            tmp_path, {"group-a/service": "a.txt", "group-b/service": "b.txt"}, mrs=("group-b/service",)
        )

        _bypass(ticket, forges["group-a/service"].head)
        assert e2e_bypass_recorded(ticket) is False

        _bypass(ticket, forges["group-b/service"].head)
        assert e2e_bypass_recorded(ticket) is True
