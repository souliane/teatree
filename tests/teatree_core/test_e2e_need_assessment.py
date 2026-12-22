"""A change the overlay's paths cannot judge reads one recorded assessment; no gate asks a model."""

import os
import subprocess
from collections.abc import Collection
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents import one_shot
from teatree.core.evidence.e2e_need import ASSESSMENT_KEY, E2eAssessment, E2eNeed, assessed_not_visible, record_of
from teatree.core.gates.dod_gate import is_ui_visible
from teatree.core.gates.e2e_mandatory_gate import E2EMandatoryGateError, check_e2e_mandatory, resolve_gate_inputs
from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_checkouts import checkout_heads
from teatree.core.models.ticket_e2e_route import change_needs_e2e, diff_display_impacting
from teatree.core.overlays.review import ReviewHooks
from teatree.merge_gates import e2e_need_assessor
from teatree.seam_default.overlay import DefaultOverlay
from tests._decision_model_kit import DecisionModelStub, choosing
from tests._git_repo import run_git
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core.models._shared import _init_repo_with_branch

_ROUTE = "teatree.core.models.ticket_e2e_route"
_GATE = "teatree.core.gates.e2e_mandatory_gate"
_RECORD = "teatree.core.evidence.e2e_need_record"
_NO = E2eAssessment(visible=False, confident=True, reason="a rename", model="model-x")
_SHA = "1" * 40


class _UnsureReview(ReviewHooks):
    """Every ``.txt`` path is unsure and every other path visible; ``forced`` overrides the verdict."""

    def __init__(self, answer: E2eAssessment | None = None, forced: E2eNeed | None = None) -> None:
        self.answer = answer
        self.forced = forced
        self.asked: list[dict[str, str]] = []

    def classify_e2e_need(self, changed_files: list[str]) -> E2eNeed:
        if self.forced is not None:
            return self.forced
        needs = {E2eNeed.UNCERTAIN if path.endswith(".txt") else E2eNeed.YES for path in changed_files}
        if E2eNeed.YES in needs:
            return E2eNeed.YES
        return E2eNeed.UNCERTAIN if needs else E2eNeed.NO

    def assess_e2e_need(self, changes: dict[str, str], *, repositories: Collection[str] = ()) -> E2eAssessment | None:
        self.asked.append(dict(changes))
        return self.answer


class _AssessedByTheDefault(_UnsureReview):
    """The paths above, and the default overlay's assessor reading what they leave unsure."""

    def assess_e2e_need(self, changes: dict[str, str], *, repositories: Collection[str] = ()) -> E2eAssessment | None:
        return DefaultOverlay().assess_e2e_need(changes, repositories=repositories)


class _Overlay(StubOverlay):
    def __init__(self, review: ReviewHooks) -> None:
        super().__init__()
        bind_hooks(self, review)


class _CheckoutCase(TestCase):
    """A ticket with one checkout whose branch is one commit ahead of main (a ``f0.txt`` change)."""

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(
            issue_url="https://example.com/i/60", overlay="t3-teatree", role=Ticket.Role.AUTHOR
        )
        self.repo = self._tmp_path / "web"
        _init_repo_with_branch(self.repo, branch="feature", commits_ahead=1)
        Worktree.objects.create(
            ticket=self.ticket, repo_path="web", branch="feature", extra={"worktree_path": str(self.repo)}
        )
        # The fixture repo has no `origin`, so the diff base is main's own tip, named by SHA.
        main_tip = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "main"],  # noqa: S607 — test git on PATH
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.enterContext(patch.dict(os.environ, {"T3_DIFF_COVERAGE_BASE": main_tip}))

    def _commit_in(self, repo: Path, name: str) -> None:
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        (repo / name).write_text("x\n")
        for args in (["add", name], ["commit", "-m", f"add {name}"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)  # noqa: S607 — test git on PATH

    def _head(self) -> str:
        return checkout_heads(self.ticket)[0]

    def _store(self, record: object) -> None:
        self.ticket.merge_extra(set_keys={ASSESSMENT_KEY: record})  # ty: ignore[invalid-argument-type]
        self.ticket.refresh_from_db()

    def _record(self, assessment: E2eAssessment = _NO, files: tuple[str, ...] = ("f0.txt",)) -> None:
        self._store(record_of(assessment, heads=checkout_heads(self.ticket), files=files))


class TestAssessedNotVisible(_CheckoutCase):
    def test_a_confident_no_at_these_heads_covering_these_files_counts(self) -> None:
        self._record()

        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is True

    def test_a_subset_of_the_assessed_files_counts_and_a_file_outside_it_does_not(self) -> None:
        self._record(files=("f0.txt", "f1.txt"))

        assert assessed_not_visible(self.ticket, ["f1.txt"], head_sha=self._head()) is True
        assert assessed_not_visible(self.ticket, ["f0.txt", "other.txt"], head_sha=self._head()) is False

    def test_only_a_confident_no_counts(self) -> None:
        for assessment in (
            E2eAssessment(visible=False, confident=False, reason="unsure"),
            E2eAssessment(visible=True, confident=True, reason="a validator"),
            E2eAssessment(visible=True, confident=False, reason="unavailable"),
        ):
            with self.subTest(assessment=assessment):
                self._record(assessment)

                assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False

    def test_a_head_that_moved_after_the_assessment_makes_it_stale(self) -> None:
        self._record()
        self._commit_in(self.repo, "f9.txt")

        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False

    def test_a_missing_or_malformed_record_is_no_assessment(self) -> None:
        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False
        good = dict(record_of(_NO, heads=checkout_heads(self.ticket), files=["f0.txt"]))
        for bad in (
            "nonsense",
            {**good, "heads": "abc"},
            {**good, "files": None},
            {key: value for key, value in good.items() if key != "confident"},
            {**good, "visible": "no"},
            {**good, "heads": []},
        ):
            with self.subTest(bad=bad):
                self._store(bad)

                assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False

    def test_a_ticket_with_no_checkout_never_has_a_current_assessment(self) -> None:
        bare = Ticket.objects.create(issue_url="https://example.com/i/61", overlay="t3-teatree")
        bare.merge_extra(set_keys={ASSESSMENT_KEY: record_of(_NO, heads=[_SHA], files=["f0.txt"])})  # ty: ignore[invalid-argument-type]
        bare.refresh_from_db()

        assert assessed_not_visible(bare, ["f0.txt"], head_sha=_SHA) is False

    def test_the_record_binds_every_checkout_head_of_a_two_repo_ticket(self) -> None:
        other = self._tmp_path / "api"
        _init_repo_with_branch(other, branch="feature", commits_ahead=1)
        Worktree.objects.create(
            ticket=self.ticket, repo_path="api", branch="feature", extra={"worktree_path": str(other)}
        )
        self._record(files=("f0.txt",))
        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is True

        self._commit_in(other, "f7.txt")

        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False


class TestTheGateReadsTheRecord(_CheckoutCase):
    def _inputs(self, review: _UnsureReview, files: list[str], head_sha: str | None = None):
        with patch(f"{_GATE}.get_overlay", return_value=_Overlay(review)):
            return resolve_gate_inputs(self.ticket, read_diff=lambda: files, head_sha=head_sha or self._head())

    def test_an_unsure_change_with_no_assessment_needs_e2e_and_names_the_command(self) -> None:
        review = _UnsureReview()

        inputs = self._inputs(review, ["f0.txt"])

        assert (inputs.display_impacting, inputs.uncertain) == (True, True)
        with pytest.raises(E2EMandatoryGateError, match=f"assess-e2e {self.ticket.pk}"):
            check_e2e_mandatory(inputs)
        assert review.asked == []

    def test_a_confident_no_for_these_heads_and_files_lifts_the_requirement_without_a_model_turn(self) -> None:
        self._record()
        review = _UnsureReview()

        inputs = self._inputs(review, ["f0.txt"])

        assert (inputs.display_impacting, inputs.uncertain) == (False, False)
        check_e2e_mandatory(inputs)
        assert review.asked == []

    def test_a_record_made_at_another_head_than_the_one_gated_keeps_the_requirement(self) -> None:
        self._record()

        inputs = self._inputs(_UnsureReview(), ["f0.txt"], head_sha=_SHA)

        assert (inputs.display_impacting, inputs.uncertain) == (True, True)
        with pytest.raises(E2EMandatoryGateError, match=f"assess-e2e {self.ticket.pk}"):
            check_e2e_mandatory(inputs)

    def test_a_stale_record_keeps_the_requirement(self) -> None:
        self._record()
        self._commit_in(self.repo, "f9.txt")

        inputs = self._inputs(_UnsureReview(), ["f0.txt"])

        assert (inputs.display_impacting, inputs.uncertain) == (True, True)

    def test_a_visible_path_beside_an_unsure_one_is_visible_and_not_unsure(self) -> None:
        self._record()

        inputs = self._inputs(_UnsureReview(), ["f0.txt", "app/view.html"])

        assert (inputs.display_impacting, inputs.uncertain) == (True, False)

    def test_an_overlay_that_only_answers_the_two_way_verdict_is_never_unsure(self) -> None:
        class _TwoWay(ReviewHooks):
            def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
                return "app/view.html" in changed_files

        assert _TwoWay().classify_e2e_need(["app/view.html"]) is E2eNeed.YES
        assert _TwoWay().classify_e2e_need(["f0.txt"]) is E2eNeed.NO


class TestTheSharedVerdict(_CheckoutCase):
    def test_a_ticket_with_no_mandatory_scope_has_no_verdict_and_schedules_no_e2e(self) -> None:
        with patch(f"{_ROUTE}.scoped_review", return_value=None):
            assert diff_display_impacting(self.ticket) is None
            assert change_needs_e2e(self.ticket) is False

    def test_the_scheduling_reads_the_recorded_assessment_through_the_resolver(self) -> None:
        review = _UnsureReview()
        self._record(files=("f0.txt",))
        with (
            patch(f"{_ROUTE}.scoped_review", return_value=review),
            patch(f"{_GATE}.get_overlay", return_value=_Overlay(review)),
        ):
            assert diff_display_impacting(self.ticket) is False
            assert change_needs_e2e(self.ticket) is False

            self._commit_in(self.repo, "f9.txt")

            assert diff_display_impacting(self.ticket) is True
            assert change_needs_e2e(self.ticket) is True

    def test_the_dod_gate_defers_to_the_shared_verdict_on_a_frontend_repo(self) -> None:
        self.ticket.repos = ["web"]
        for verdict, expected in ((False, False), (True, True), (None, True)):
            with (
                self.subTest(verdict=verdict),
                patch("teatree.core.gates.dod_gate._frontend_repos", return_value=["web"]),
                patch(f"{_ROUTE}.diff_display_impacting", return_value=verdict),
            ):
                assert is_ui_visible(self.ticket) is expected

    def test_the_dod_gate_never_consults_the_diff_for_a_repo_that_is_not_frontend(self) -> None:
        self.ticket.repos = ["api"]
        with (
            patch("teatree.core.gates.dod_gate._frontend_repos", return_value=["web"]),
            patch(f"{_ROUTE}.diff_display_impacting") as shared,
        ):
            assert is_ui_visible(self.ticket) is False
        shared.assert_not_called()


class TestAssessE2eCommand(_CheckoutCase):
    def _run(self, review: _UnsureReview) -> None:
        with patch(f"{_RECORD}.get_overlay", return_value=_Overlay(review)):
            call_command("ticket", "assess-e2e", str(self.ticket.pk))
        self.ticket.refresh_from_db()

    def test_a_confident_no_is_recorded_bound_to_the_heads_and_files(self) -> None:
        review = _UnsureReview(answer=_NO)

        self._run(review)

        record = self.ticket.extra[ASSESSMENT_KEY]
        assert (record["visible"], record["confident"], record["model"]) == (False, True, "model-x")
        assert record["heads"] == sorted(checkout_heads(self.ticket))
        assert record["files"] == ["f0.txt"]
        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is True
        assert list(review.asked[0]) == ["f0.txt"]
        assert "+0" in review.asked[0]["f0.txt"]

    def test_a_visible_answer_is_recorded_and_lifts_nothing(self) -> None:
        self._run(_UnsureReview(answer=E2eAssessment(visible=True, confident=True, reason="a validator")))

        assert self.ticket.extra[ASSESSMENT_KEY]["visible"] is True
        assert assessed_not_visible(self.ticket, ["f0.txt"], head_sha=self._head()) is False

    def test_the_diffs_reach_the_decision_model_only_from_a_checkout_in_the_owners_namespace(self) -> None:
        register_owner_aliases("acme")
        run_git(self.repo, "remote", "add", "origin", "https://forge.example.invalid/company/web.git")
        for namespace, read in (("company", False), ("acme", True)):
            run_git(self.repo, "remote", "set-url", "origin", f"https://forge.example.invalid/{namespace}/web.git")
            with (
                self.subTest(namespace=namespace),
                patch.object(e2e_need_assessor, "credentialed_harness"),
                patch.object(e2e_need_assessor, "resolve_tier", return_value="model-x"),
                patch.object(one_shot, "run_one_shot_strict", return_value='{"visible": "yes", "confident": true}'),
                DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            ):
                self._run(_AssessedByTheDefault())

            assert [("f0.txt" in body["state"]) for body in model.bodies] == ([True] if read else [])

    def test_a_change_the_paths_settle_is_reported_and_nothing_is_recorded(self) -> None:
        review = _UnsureReview(answer=_NO, forced=E2eNeed.YES)

        self._run(review)

        assert ASSESSMENT_KEY not in (self.ticket.extra or {})
        assert review.asked == []

    def test_an_overlay_with_no_assessor_refuses_and_records_nothing(self) -> None:
        with pytest.raises(SystemExit) as refused:
            self._run(_UnsureReview(answer=None))

        assert refused.value.code == 1
        assert ASSESSMENT_KEY not in (self.ticket.extra or {})

    def test_a_ticket_with_no_checkout_refuses(self) -> None:
        bare = Ticket.objects.create(issue_url="https://example.com/i/62", overlay="t3-teatree")

        with (
            patch(f"{_RECORD}.get_overlay", return_value=_Overlay(_UnsureReview(answer=_NO))),
            pytest.raises(SystemExit) as refused,
        ):
            call_command("ticket", "assess-e2e", str(bare.pk))

        assert refused.value.code == 1
