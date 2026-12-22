"""The live-measurement criterion does not apply to a change that touches only test files.

The planning criterion "the plan cites at least one measurement of
the LIVE system" is withheld when every recorded pull request of the ticket, and the one being
judged, touches only files under a ``tests/`` or ``test/`` directory; every other criterion stays.
A diff with any other file keeps it, and a diff that cannot be read puts a withheld one back.

Only the GitLab HTTP client is stubbed; the rubric, the merge keystone, the gate and the DB are real.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.rubric_gate import RubricNotSatisfiedError, check_rubric_satisfied
from teatree.core.merge import MergePreconditionError, merge_ticket_pr
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import MergeClear, PullRequest, ReviewVerdict, Rubric, Task, Ticket
from teatree.core.models.rubric_phase_criteria import LIVE_MEASUREMENT, PHASE_CRITERIA, TEST_ONLY_REASON
from teatree.core.models.rubric_test_only import apply_test_only_rule
from teatree.loop.scanners.pr_sweep import PrSummary
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.pr_sweep_review_gate import ReviewArmContext, rubric_hold
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import planned_ticket
from tests.teatree_core.conftest import record_merge_prerequisites_for_test, seed_merge_safe_verdict

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SHA = "a" * 40
_GRADER = "cold-reviewer"
_CITATION = "unit: tests/teatree_core/models/test_rubric_test_only.py"
_SLUG = "souliane/teatree"
_PR = 2241
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR}"
_OTHER_PR = 77
_OTHER_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_OTHER_PR}"
_TEST_FILE = "evidence/tests/test_evidence_rule_checker.py"
_SOURCE_FILE = "evidence/rule_checker.py"
_OTHER = "[behaviour] the proof rule refuses a business without a creation date"


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _graded_rubric(ticket: Ticket, *, live: str = "fail") -> Rubric:
    rubric = Rubric.populate(ticket, [LIVE_MEASUREMENT, _OTHER])
    for criterion in rubric.criteria.all():
        status = live if criterion.text == LIVE_MEASUREMENT else "pass"
        criterion.record_grade(status=status, grader_identity=_GRADER, reviewed_sha=_SHA, rationale=_CITATION)
    return rubric


class _PerPrGitLabStub(GitLabApiStub):
    """A GitLab stub whose changed-file answer depends on the merge request it is asked about."""

    def __init__(self, changed_by_pr: dict[int, tuple[str, ...]]) -> None:
        super().__init__(sha=_SHA, changed_paths=changed_by_pr[_PR])
        self.changed_by_pr = changed_by_pr

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        for pr_id, changed in self.changed_by_pr.items():
            if f"/merge_requests/{pr_id}/diffs" in endpoint:
                self.calls.append(endpoint)
                return [{"new_path": path} for path in changed]
        return super().get_json_paginated(endpoint, require_list=require_list)


def _record_pr(ticket: Ticket, pr_id: int, url: str) -> None:
    PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, repo=_SLUG, iid=str(pr_id), url=url)


def _unreadable() -> list[str]:
    msg = "forge did not answer"
    raise OSError(msg)


def _merge(ticket: Ticket, *, changed: tuple[str, ...], stub: GitLabApiStub | None = None) -> None:
    record_merge_prerequisites_for_test(ticket, _SHA)
    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=_PR,
        slug=_SLUG,
        reviewed_sha=_SHA,
        reviewer_identity=_GRADER,
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.DOCS,
        host_kind="gitlab",
    )
    seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
    stub = stub or GitLabApiStub(sha=_SHA, changed_paths=changed)
    with patch_gitlab(stub):
        merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")


def _texts(ticket: Ticket) -> list[str]:
    rubric = Rubric.objects.active_for_ticket(ticket)
    assert rubric is not None
    return list(rubric.criteria.values_list("text", flat=True))


def _withheld(ticket: Ticket) -> list[dict[str, str | int]]:
    return list((Ticket.objects.get(pk=ticket.pk).extra or {}).get("rubric_withheld") or [])


class TestTestPath(TestCase):
    def test_a_production_file_named_like_a_test_keeps_the_criterion(self) -> None:
        for path in (
            "vendor/teatree/src/teatree/core/evidence/test_plan_blocked_gate.py",
            "src/teatree/ops/e2e/test_plan.py",
            "overlay/scripts/test_plan/completion.py",
            _SOURCE_FILE,
        ):
            with self.subTest(path=path):
                ticket = Ticket.objects.create(overlay="t3-teatree")
                Rubric.populate(ticket, [LIVE_MEASUREMENT, _OTHER])

                assert apply_test_only_rule(ticket, [path]) == ""

                assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]

    def test_a_file_under_a_test_directory_withholds_the_criterion(self) -> None:
        for path in (
            _TEST_FILE,
            "evidence/tests/conftest.py",
            "src/pkg/test/fixtures/payload.json",
            "tests/helpers.py",
        ):
            with self.subTest(path=path):
                ticket = Ticket.objects.create(overlay="t3-teatree")
                Rubric.populate(ticket, [LIVE_MEASUREMENT, _OTHER])

                assert apply_test_only_rule(ticket, [path]) == "withheld"

                assert _texts(ticket) == [_OTHER]


class TestMergeGate(TestCase):
    def test_a_test_only_diff_merges_with_the_live_measurement_criterion_failed(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _graded_rubric(ticket)

        _merge(ticket, changed=(_TEST_FILE, "evidence/tests/conftest.py"))

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert _texts(ticket) == [_OTHER]
        [record] = _withheld(ticket)
        assert record["text"] == LIVE_MEASUREMENT
        assert record["reason"] == TEST_ONLY_REASON
        assert "only test files" in TEST_ONLY_REASON

    def test_a_diff_with_a_non_test_file_keeps_the_criterion_and_its_fail(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _graded_rubric(ticket)

        with pytest.raises(MergePreconditionError, match="FAIL"):
            _merge(ticket, changed=(_TEST_FILE, _SOURCE_FILE))

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]
        assert _withheld(ticket) == []

    def test_the_other_criteria_still_gate_a_test_only_diff(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        rubric = _graded_rubric(ticket)
        rubric.criteria.get(text=_OTHER).record_grade(status="fail", grader_identity=_GRADER, reviewed_sha=_SHA)

        with pytest.raises(MergePreconditionError, match="FAIL"):
            _merge(ticket, changed=(_TEST_FILE,))

        assert _texts(ticket) == [_OTHER]

    def test_a_non_test_file_added_after_the_withhold_brings_the_criterion_back_ungraded(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _graded_rubric(ticket)
        apply_test_only_rule(ticket, [_TEST_FILE])
        assert _texts(ticket) == [_OTHER]

        with pytest.raises(MergePreconditionError, match="ungraded"):
            _merge(ticket, changed=(_TEST_FILE, _SOURCE_FILE))

        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]
        assert _withheld(ticket) == []

    def test_an_unreadable_diff_keeps_the_criterion(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _graded_rubric(ticket)

        with pytest.raises(RubricNotSatisfiedError, match="FAIL"):
            check_rubric_satisfied(ticket, _SHA, transition="merge", read_diff=_unreadable)
        with pytest.raises(RubricNotSatisfiedError, match="FAIL"):
            check_rubric_satisfied(ticket, _SHA, transition="merge", read_diff=list)

        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]

    def test_an_unreadable_diff_after_a_withhold_brings_the_criterion_back_ungraded(self) -> None:
        for read in (_unreadable, list):
            with self.subTest(read=read.__name__):
                ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
                _graded_rubric(ticket)
                assert apply_test_only_rule(ticket, [_TEST_FILE]) == "withheld"

                with pytest.raises(RubricNotSatisfiedError, match="ungraded"):
                    check_rubric_satisfied(ticket, _SHA, transition="merge", read_diff=read)

                assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]
                assert _withheld(ticket) == []


class TestTicketWide(TestCase):
    def _ticket(self) -> Ticket:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _graded_rubric(ticket)
        _record_pr(ticket, _PR, _URL)
        _record_pr(ticket, _OTHER_PR, _OTHER_URL)
        return ticket

    def test_a_test_only_pull_request_keeps_the_criterion_when_another_pull_request_touches_code(self) -> None:
        ticket = self._ticket()
        stub = _PerPrGitLabStub({_PR: (_TEST_FILE,), _OTHER_PR: (_SOURCE_FILE,)})

        with pytest.raises(MergePreconditionError, match="FAIL"):
            _merge(ticket, changed=(), stub=stub)

        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]
        assert _withheld(ticket) == []

    def test_the_criterion_is_withheld_when_every_pull_request_of_the_ticket_is_test_only(self) -> None:
        ticket = self._ticket()
        stub = _PerPrGitLabStub({_PR: (_TEST_FILE,), _OTHER_PR: ("evidence/tests/conftest.py",)})

        _merge(ticket, changed=(), stub=stub)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert _texts(ticket) == [_OTHER]

    def test_an_unreadable_other_pull_request_keeps_the_criterion(self) -> None:
        ticket = self._ticket()

        def read(query: CodeHostQuery) -> list[str]:
            if query.ref.pr_id == _OTHER_PR:
                raise OSError(query.ref.slug)
            return [_TEST_FILE]

        with (
            patch.object(CodeHostQuery, "pr_changed_paths", autospec=True, side_effect=read),
            pytest.raises(RubricNotSatisfiedError, match="FAIL"),
        ):
            check_rubric_satisfied(ticket, _SHA, transition="merge", read_diff=lambda: [_TEST_FILE])

        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]


class TestForgeReads(TestCase):
    def test_a_rubric_without_the_criterion_or_a_withheld_record_reads_no_diff(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        Rubric.populate(ticket, [_OTHER])
        reads: list[str] = []

        def read() -> list[str]:
            reads.append("read")
            return [_TEST_FILE]

        with pytest.raises(RubricNotSatisfiedError, match="ungraded"):
            check_rubric_satisfied(ticket, _SHA, transition="merge", read_diff=read)

        assert reads == []


class TestRuleScope(TestCase):
    def test_only_the_live_measurement_criterion_is_withheld(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        Rubric.populate(ticket, [LIVE_MEASUREMENT, PHASE_CRITERIA["investigation"], PHASE_CRITERIA["design"], _OTHER])

        assert apply_test_only_rule(ticket, [_TEST_FILE]) == "withheld"

        assert _texts(ticket) == [PHASE_CRITERIA["investigation"], PHASE_CRITERIA["design"], _OTHER]

    def test_a_withheld_criterion_is_not_seeded_again_by_a_later_planning_visit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        _record_pr(ticket, _PR, _URL)
        Rubric.populate(ticket, [LIVE_MEASUREMENT, _OTHER])
        apply_test_only_rule(ticket, [_TEST_FILE])

        with patch_gitlab(GitLabApiStub(changed_paths=(_TEST_FILE,))):
            Rubric.seed_phase_criterion(ticket, "planning")

        assert _texts(ticket) == [_OTHER]

    def test_a_later_planning_visit_without_a_readable_diff_brings_a_withheld_criterion_back(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        Rubric.populate(ticket, [LIVE_MEASUREMENT, _OTHER])
        apply_test_only_rule(ticket, [_TEST_FILE])

        Rubric.seed_phase_criterion(ticket, "planning")

        assert _texts(ticket) == [LIVE_MEASUREMENT, _OTHER]


class TestSeeding(TestCase):
    def _ticket_with_pr(self) -> Ticket:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://gitlab.com/{_SLUG}/-/issues/19")
        PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, repo=_SLUG, iid=str(_PR), url=_URL)
        return ticket

    def test_a_ticket_whose_pull_request_touches_only_tests_is_not_seeded_the_criterion(self) -> None:
        ticket = self._ticket_with_pr()
        Rubric.populate(ticket, [_OTHER])

        with patch_gitlab(GitLabApiStub(changed_paths=(_TEST_FILE,))):
            Rubric.seed_phase_criterion(ticket, "planning")

        assert _texts(ticket) == [_OTHER]
        assert [record["text"] for record in _withheld(ticket)] == [LIVE_MEASUREMENT]

    def test_a_ticket_whose_pull_request_touches_code_is_seeded_the_criterion(self) -> None:
        ticket = self._ticket_with_pr()

        with patch_gitlab(GitLabApiStub(changed_paths=(_SOURCE_FILE,))):
            Rubric.seed_phase_criterion(ticket, "planning")

        assert _texts(ticket) == [LIVE_MEASUREMENT]

    def test_a_ticket_without_a_pull_request_is_seeded_the_criterion(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")

        Rubric.seed_phase_criterion(ticket, "planning")

        assert _texts(ticket) == [LIVE_MEASUREMENT]


class TestGradingSweep(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=None))
        self.ticket = planned_ticket(
            overlay="t3-teatree", issue_url=f"https://gitlab.com/{_SLUG}/-/issues/19", state=Ticket.State.PR_OPENED
        )
        PullRequest.objects.create(ticket=self.ticket, overlay=self.ticket.overlay, repo=_SLUG, iid=str(_PR), url=_URL)
        rubric = Rubric.add_criteria(self.ticket, [LIVE_MEASUREMENT, _OTHER])
        assert rubric is not None
        rubric.criteria.get(text=LIVE_MEASUREMENT).record_grade(
            status="fail", grader_identity=_GRADER, reviewed_sha=_SHA
        )
        ReviewVerdict.record(
            ticket=self.ticket,
            slug=_SLUG,
            pr_id=_PR,
            reviewed_sha=_SHA,
            reviewer_identity=_GRADER,
            verdict="merge_safe",
        )

    def _hold(self, changed_by_pr: dict[int, list[str]]) -> str | None:
        pr = PrSummary(
            slug=_SLUG,
            number=_PR,
            head_sha=_SHA,
            is_draft=False,
            has_changes_requested=False,
            url=_URL,
            author="owner",
            same_repo=True,
        )
        ctx = ReviewArmContext(
            dispatcher=AutoReviewTaskDispatcher(),
            enabled=True,
            self_identities=("owner",),
            overlay=self.ticket.overlay,
        )
        with patch.object(
            CodeHostQuery,
            "pr_changed_paths",
            autospec=True,
            side_effect=lambda query: changed_by_pr[query.ref.pr_id],
        ):
            attempt = rubric_hold(pr, ctx=ctx)
        return None if attempt is None else attempt.reason

    def test_a_test_only_pull_request_drops_the_failed_criterion_and_queues_the_grading(self) -> None:
        assert self._hold({_PR: [_TEST_FILE]}) == "rubric_reviewing_required"

        assert _texts(self.ticket) == [_OTHER]
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_a_pull_request_with_code_keeps_the_failed_criterion_and_queues_nothing(self) -> None:
        assert self._hold({_PR: [_TEST_FILE, _SOURCE_FILE]}) is None

        assert _texts(self.ticket) == [LIVE_MEASUREMENT, _OTHER]
        assert not Task.objects.filter(ticket=self.ticket, phase="reviewing").exists()

    def test_a_test_only_pull_request_keeps_the_criterion_when_another_pull_request_touches_code(self) -> None:
        _record_pr(self.ticket, _OTHER_PR, _OTHER_URL)

        assert self._hold({_PR: [_TEST_FILE], _OTHER_PR: [_SOURCE_FILE]}) is None

        assert _texts(self.ticket) == [LIVE_MEASUREMENT, _OTHER]
