"""A UI ticket whose MR opened without a published green e2e run gets its e2e phase scheduled, once per head."""

import subprocess
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.agents.landing_verification import e2e_spec_unexecuted_error
from teatree.core.gates.dod_gate import has_green_e2e_artifact
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.modelkit.e2e_lane import E2eLane
from teatree.core.models import E2eMandatoryRun, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_checkout_inputs import read_published_e2e_diff
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.ticket_e2e_route import E2eFinding, E2eOutcome, e2e_finding
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.phases import schedule
from teatree.utils.pr_ref import PrRef
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._overlay_hooks import StubOverlay
from tests._published_e2e_requests import SELF_MANAGED_SERVER, PublishedE2eRequests, on_server
from tests.factories import planned_ticket
from tests.teatree_core.models._shared import _init_repo_with_branch
from tests.teatree_core.test_changed_spec_needs_its_lane_leg import (
    CLIENT,
    NOTE,
    SMOKE_SPEC,
    TRANSLATIONS,
    Scene,
    feature_checkout,
)

_ROUTE = "teatree.core.models.ticket_e2e_route"
SCREEN = "libs/feature/src/lib/page.component.html"
SECOND_SPEC = "e2e/playwright/web/tests/smoke/second.spec.ts"
THIRD_SPEC = "e2e/playwright/web/tests/smoke/third.spec.ts"


@pytest.mark.django_db
@pytest.mark.usefixtures("e2e_scene")
class TestTheE2eRunOfAnOpenRequest:
    def test_tested_sweep_schedules_the_owed_run_with_an_empty_covered_list(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, spec=SCREEN)
        scene.ticket.merge_extra(set_keys={TESTED_HEAD_KEY: scene.forge.head})
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))

        with (
            patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=()),
            forge.serving(),
        ):
            task = schedule(scene.ticket, "e2e")

        assert task is not None
        assert task.phase == "e2e"
        assert scene.ticket.e2e_task_at(scene.forge.head) == task
        assert not scene.ticket.tasks.filter(phase="reviewing").exists()

    def test_a_red_run_on_another_lane_does_not_stop_the_required_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = Scene(tmp_path)
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        settings = E2eLane(tenant="widget", targets=frozenset({"qa"}))
        monkeypatch.setattr(DefaultOverlay, "spec_paths", staticmethod(lambda: (SMOKE_SPEC,)))
        monkeypatch.setattr(DefaultOverlay, "run_provenance", staticmethod(lambda _spec: "required"))
        monkeypatch.setattr(
            DefaultOverlay, "e2e_lanes", staticmethod(lambda: {"required": settings, "other": settings})
        )
        scene.record_lane("other", "qa", result="red")

        with forge.serving():
            task = scene.ticket.schedule_e2e_after_ship()

        assert task is not None
        assert task.phase == "e2e"
        assert task_checkout_path(task) == str(scene.forge.root)
        assert scene.ticket.e2e_task_at(scene.forge.head) == task

    def test_shipping_waits_when_the_checkout_is_ahead_of_its_request(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        scene.forge.commit({SECOND_SPEC: "unpushed spec"})

        with forge.serving():
            task = scene.ticket.schedule_e2e_after_ship()

        assert task is None
        assert not scene.ticket.tasks.filter(phase="e2e").exists()

        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        with forge.serving():
            assert scene.ticket.schedule_e2e_after_ship() is not None
        assert scene.ticket.e2e_task_at(scene.forge.head) is not None

    def test_shipping_does_not_use_a_checkout_of_another_request_in_the_same_repo(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        forge = PublishedE2eRequests()
        forge.publish(
            FakeMergeRequest(
                NOTE.split("#")[0],
                head=scene.forge.head,
                source_branch="another",
                diffs=[{"new_path": SMOKE_SPEC, "old_path": SMOKE_SPEC}],
            )
        )

        with forge.serving():
            task = scene.ticket.schedule_e2e_after_ship()

        assert task is None

    @staticmethod
    def _two_checkouts(tmp_path: Path) -> tuple[Scene, str]:
        scene = Scene(tmp_path)
        second = feature_checkout(tmp_path / "second", {SECOND_SPEC: "other spec"})
        for checkout in (scene.forge, second):
            checkout._git("config", "teatree.targetBranch", "refs/heads/main")
        Worktree.objects.create(
            ticket=scene.ticket, repo_path=TRANSLATIONS, branch="feature", extra={"worktree_path": str(second.root)}
        )
        return scene, second.head

    def test_ticket_wide_spec_requirements_include_both_checkouts(self, tmp_path: Path) -> None:
        scene, _ = self._two_checkouts(tmp_path)
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)):
            assert set(scene.ticket.e2e_specs_to_run()) == {SMOKE_SPEC, SECOND_SPEC}

    @pytest.mark.parametrize(
        "unrelated_note", [NOTE.replace(CLIENT, TRANSLATIONS), NOTE.replace("gitlab.com", "gitlab.example.test")]
    )
    def test_ticket_wide_status_uses_red_runs_at_the_observed_repository(
        self, tmp_path: Path, unrelated_note: str
    ) -> None:
        scene = Scene(tmp_path)
        scene.forge._git("remote", "add", "origin", f"https://gitlab.com/{CLIENT}.git")
        scene.record_lane("other", "qa", result="red", note=unrelated_note)

        assert e2e_finding(scene.ticket).outcome is E2eOutcome.NO_RUN

        scene.record_lane("other", "qa", result="red")

        assert e2e_finding(scene.ticket).outcome is E2eOutcome.RED

    def test_the_ticket_wide_evidence_requires_the_spec_of_each_checkout_at_its_head(self, tmp_path: Path) -> None:
        scene, second = self._two_checkouts(tmp_path)
        scene.record_green(tenant="", target="dev")
        scene.record_green(tenant="", target="dev", spec=SECOND_SPEC)

        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)):
            assert not has_green_e2e_artifact(scene.ticket)
            E2eMandatoryRun.objects.filter(ticket=scene.ticket, spec=SECOND_SPEC).update(head_sha=second)
            assert has_green_e2e_artifact(scene.ticket)

    def test_the_queued_e2e_uses_the_second_requests_checkout(self, tmp_path: Path) -> None:
        scene, second = self._two_checkouts(tmp_path)
        second_url = f"https://gitlab.com/{TRANSLATIONS}/-/merge_requests/9"
        PullRequest.objects.create(ticket=scene.ticket, url=second_url, repo=TRANSLATIONS, iid="9")
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        forge.publish_checkout(second_url, str(tmp_path / "second"))
        scene.record_green(tenant="", target="dev")

        with (
            patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)),
            forge.serving(),
        ):
            task = scene.ticket.schedule_e2e_after_ship()

        assert task is not None
        assert scene.ticket.e2e_task_at(second) == task
        assert task_checkout_path(task) == str(tmp_path / "second")

    @staticmethod
    def _bound_to_a_spec_the_local_diff_lacks(tmp_path: Path) -> tuple[Scene, Task]:
        scene = Scene(tmp_path)
        scene.forge.checkout("main")
        scene.forge.commit({SECOND_SPEC: "another spec"})
        scene.forge.checkout("feature")
        scene.forge._git("merge", "--no-edit", "main")
        scene.forge._git("config", "teatree.targetBranch", "refs/heads/main")
        forge = PublishedE2eRequests()
        forge.publish(
            FakeMergeRequest(
                NOTE.split("#")[0],
                head=scene.forge.head,
                source_branch="feature",
                diffs=[{"new_path": SMOKE_SPEC}, {"new_path": SECOND_SPEC}],
            )
        )

        with forge.serving():
            task = scene.ticket.schedule_e2e_after_ship()

        assert task is not None
        assert SECOND_SPEC in task.execution_reason
        return scene, task

    def test_completion_covers_the_specs_in_the_published_diff(self, tmp_path: Path) -> None:
        scene, task = self._bound_to_a_spec_the_local_diff_lacks(tmp_path)
        scene.record_green(tenant="", target="dev")
        assert e2e_spec_unexecuted_error(task)

        scene.record_green(tenant="", target="dev", spec=SECOND_SPEC)
        assert e2e_spec_unexecuted_error(task) == ""

    def test_completion_keeps_the_published_specs_after_the_checkout_moves(self, tmp_path: Path) -> None:
        scene, task = self._bound_to_a_spec_the_local_diff_lacks(tmp_path)
        scene.forge.commit({"README.txt": "a change outside the test plans"})
        scene.record_green(tenant="", target="dev")

        assert SECOND_SPEC in e2e_spec_unexecuted_error(task)

        scene.record_green(tenant="", target="dev", spec=SECOND_SPEC)
        assert e2e_spec_unexecuted_error(task) == ""

    def test_completion_also_needs_the_specs_the_moved_checkout_adds(self, tmp_path: Path) -> None:
        scene, task = self._bound_to_a_spec_the_local_diff_lacks(tmp_path)
        scene.forge.commit({THIRD_SPEC: "a spec added after the request was read"})
        scene.record_green(tenant="", target="dev")
        scene.record_green(tenant="", target="dev", spec=SECOND_SPEC)

        assert THIRD_SPEC in e2e_spec_unexecuted_error(task)

        scene.record_green(tenant="", target="dev", spec=THIRD_SPEC)
        assert e2e_spec_unexecuted_error(task) == ""

    def test_completion_accepts_the_spec_the_run_wrote_and_committed(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path, spec=SCREEN)
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        with forge.serving():
            task = scene.ticket.schedule_e2e_after_ship()
        assert task is not None

        scene.forge.commit({SECOND_SPEC: "the spec that proves the screen"})
        scene.record_green(tenant="", target="dev", spec=SECOND_SPEC)

        assert e2e_spec_unexecuted_error(task) == ""

    def test_the_published_diff_is_read_on_the_server_its_request_names(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        request = PullRequest.objects.get(ticket=scene.ticket)
        request.url = request.url.replace("gitlab.com", "gitlab.example.test")
        request.save(update_fields=["url"])
        forge = PublishedE2eRequests()
        forge.publish_checkout(request.url, str(scene.forge.root))

        with on_server(SELF_MANAGED_SERVER), forge.serving() as built:
            assert scene.ticket.schedule_e2e_after_ship() is not None

        servers = {call.kwargs.get("base_url") for call in cast("MagicMock", built).call_args_list}
        assert servers == {SELF_MANAGED_SERVER}

    def test_a_request_off_the_configured_server_is_unread(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        url = NOTE.split("#")[0].replace("gitlab.com", "gitlab.other.test")
        forge = PublishedE2eRequests()
        forge.publish_checkout(url, str(scene.forge.root))

        with on_server(SELF_MANAGED_SERVER), forge.serving():
            assert read_published_e2e_diff(url).failed

    def test_a_merge_hold_queues_the_run_of_the_held_request_in_its_own_checkout(self, tmp_path: Path) -> None:
        scene, second = self._two_checkouts(tmp_path)
        second_url = f"https://gitlab.com/{TRANSLATIONS}/-/merge_requests/9"
        request = PullRequest.objects.create(ticket=scene.ticket, url=second_url, repo=TRANSLATIONS, iid="9")
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        forge.publish_checkout(second_url, str(tmp_path / "second"))
        scene.record_green(tenant="", target="dev")

        with (
            patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)),
            forge.serving(),
            pytest.raises(MergePreconditionError),
        ):
            assert_ticket_scoped_gates(
                PrRef(TRANSLATIONS, 9), head_sha=second, read_diff=lambda: [SECOND_SPEC], read_deleted=list
            )

        task = scene.ticket.e2e_task_at(second)
        assert task is not None
        target = E2eTaskTarget.read(task.phase, task.execution_reason)
        assert target is not None
        assert (target.request_id, task_checkout_path(task)) == (request.pk, str(tmp_path / "second"))

    def test_a_merge_hold_queues_the_run_when_the_only_checkout_is_behind_its_request(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({SECOND_SPEC: "pushed from elsewhere"})
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        published = scene.forge.head
        scene.forge._git("update-ref", "refs/remotes/origin/feature", published)
        scene.forge._git("reset", "-q", "--hard", "HEAD~1")

        with forge.serving(), pytest.raises(MergePreconditionError):
            assert_ticket_scoped_gates(
                PrRef(CLIENT, 64), head_sha=published, read_diff=lambda: [SMOKE_SPEC, SECOND_SPEC], read_deleted=list
            )

        assert scene.ticket.e2e_task_at(published) is not None

    def test_a_merge_hold_queues_no_run_when_the_checkout_cannot_say_what_it_holds(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({SECOND_SPEC: "pushed from elsewhere"})
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        published = scene.forge.head
        scene.forge._git("reset", "-q", "--hard", "HEAD~1")

        with forge.serving(), pytest.raises(MergePreconditionError):
            assert_ticket_scoped_gates(
                PrRef(CLIENT, 64), head_sha=published, read_diff=lambda: [SMOKE_SPEC, SECOND_SPEC], read_deleted=list
            )

        assert not scene.ticket.tasks.filter(phase="e2e").exists()

    def test_a_merge_hold_queues_no_run_for_a_checkout_ahead_of_its_request(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        forge = PublishedE2eRequests()
        forge.publish_checkout(NOTE.split("#")[0], str(scene.forge.root))
        published = scene.forge.head
        scene.forge._git("update-ref", "refs/remotes/origin/feature", published)
        scene.forge.commit({SECOND_SPEC: "not pushed yet"})

        with forge.serving(), pytest.raises(MergePreconditionError):
            assert_ticket_scoped_gates(
                PrRef(CLIENT, 64), head_sha=published, read_diff=lambda: [SMOKE_SPEC], read_deleted=list
            )

        assert not scene.ticket.tasks.filter(phase="e2e").exists()

    @pytest.mark.parametrize("ran_its_own_spec", [False, True])
    def test_completion_checks_the_specs_and_runs_of_the_task_head(
        self, tmp_path: Path, *, ran_its_own_spec: bool
    ) -> None:
        scene, second = self._two_checkouts(tmp_path)
        task = Task.objects.create(
            ticket=scene.ticket,
            session=Session.objects.create(ticket=scene.ticket, agent_id="e2e"),
            phase="e2e",
            execution_reason=f"Run the changed specs (head {second[:12]})",
        )
        evidence = (second, SECOND_SPEC) if ran_its_own_spec else (scene.forge.head, SMOKE_SPEC)
        E2eMandatoryRun.objects.create(ticket=scene.ticket, head_sha=evidence[0], spec=evidence[1], result="green")

        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(CLIENT, TRANSLATIONS)):
            assert SECOND_SPEC in scene.ticket.e2e_specs_to_run()
            assert (e2e_spec_unexecuted_error(task) == "") is ran_its_own_spec


class TestE2eAfterTheMrOpens(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        self.ticket = planned_ticket(
            overlay="acme",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.SELF_REVIEWED,
            issue_url="https://example.com/i/41",
        )
        self.repo = self._tmp_path / "web"
        _init_repo_with_branch(self.repo, branch="feature", commits_ahead=1)
        self._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
        Worktree.objects.create(
            ticket=self.ticket, repo_path="web", branch="feature", extra={"worktree_path": str(self.repo)}
        )
        self.request = PullRequest.objects.create(
            ticket=self.ticket,
            overlay="acme",
            url="https://gitlab.com/acme/web/-/merge_requests/7",
            repo="acme/web",
            iid="7",
        )
        self.overlay = StubOverlay()
        self.forge = PublishedE2eRequests()
        self.enterContext(self.forge.serving())
        self.enterContext(
            patch(
                "teatree.core.overlay_loader._discover_overlays",
                return_value={"t3-teatree": self.overlay, "acme": self.overlay},
            )
        )

    def _git(self, *args: str) -> str:
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        done = subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=env, capture_output=True, text=True)  # noqa: S607 — test git on PATH
        return done.stdout.strip()

    def _ship(self, *, shows: bool = True, outcome: E2eOutcome = E2eOutcome.NO_RUN) -> None:
        self.ticket.refresh_from_db()
        self.forge.publish_checkout(self.request.url, str(self.repo))
        with (
            patch.object(self.overlay, "classify_customer_display_impact", return_value=shows),
            patch(f"{_ROUTE}.e2e_finding", return_value=E2eFinding(outcome)),
            patch.object(Ticket, "refuse_unless_shippable"),
        ):
            self.ticket.ship()
            self.ticket.save()

    def _e2e_tasks(self) -> list[Task]:
        return list(Task.objects.filter(ticket=self.ticket, phase="e2e"))

    def test_shipping_a_ui_ticket_with_no_run_schedules_its_e2e_naming_the_head(self) -> None:
        self._ship()

        [task] = self._e2e_tasks()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PR_OPENED
        assert task.status == Task.Status.PENDING
        assert self._git("rev-parse", "HEAD")[:12] in task.execution_reason

    def test_shipping_again_at_the_same_head_schedules_nothing_more_even_after_the_run_ended(self) -> None:
        self._ship()
        self._e2e_tasks()[0].fail(reason="run ended", by_holder=False)

        self._ship()

        assert len(self._e2e_tasks()) == 1

    def test_a_failed_e2e_task_is_the_run_of_its_head_for_shipping_and_not_for_the_sweeps_rerun(self) -> None:
        self._ship()
        head = self._git("rev-parse", "HEAD")
        [task] = self._e2e_tasks()
        assert self.ticket.e2e_task_at(head) == task
        assert self.ticket.e2e_task_at(head, failed_counts=False) == task

        task.fail(reason="run ended", by_holder=False)

        assert self.ticket.e2e_task_at(head) == task
        assert self.ticket.e2e_task_at(head, failed_counts=False) is None

    def test_a_new_head_gets_its_own_e2e_task(self) -> None:
        self._ship()
        (self.repo / "more.txt").write_text("x")
        self._git("add", "more.txt")
        self._git("commit", "-m", "more")
        self._e2e_tasks()[0].fail(reason="superseded", by_holder=False)

        self._ship()

        assert len(self._e2e_tasks()) == 2

    def test_a_head_that_already_has_a_recorded_run_schedules_nothing(self) -> None:
        for outcome in (E2eOutcome.PUBLISHED_GREEN, E2eOutcome.RED):
            with self.subTest(outcome=outcome):
                self.ticket.state = Ticket.State.SELF_REVIEWED
                self.ticket.save()

                self._ship(outcome=outcome)

                assert self._e2e_tasks() == []

    def test_a_ticket_whose_change_does_not_show_schedules_nothing(self) -> None:
        self._ship(shows=False)

        assert self._e2e_tasks() == []

    def test_a_reviewer_ticket_schedules_nothing(self) -> None:
        self.ticket.role = Ticket.Role.REVIEWER
        self.ticket.save()

        self._ship()

        assert self._e2e_tasks() == []

    def test_a_ticket_whose_e2e_task_cannot_be_minted_still_ships(self) -> None:
        unplanned = Ticket.objects.create(
            issue_url="https://example.com/i/42", overlay="acme", state=Ticket.State.SELF_REVIEWED
        )
        Worktree.objects.create(
            ticket=unplanned, repo_path="web", branch="feature", extra={"worktree_path": str(self.repo)}
        )
        PullRequest.objects.filter(pk=self.request.pk).update(ticket=unplanned)
        self.ticket = unplanned

        self._ship()

        unplanned.refresh_from_db()
        assert unplanned.state == Ticket.State.PR_OPENED
        assert self._e2e_tasks() == []
