"""The smoke run of a deployed version: filed once when it runs, started with no card, earlier open runs closed."""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.backend_protocols import IssueClose, IssueCloseReason
from teatree.core.issue_writes.issue_origin import AUTOMATIC_ISSUES_SETTING
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.ticket_start_record import StartSource, approve_start, start_approval
from teatree.deployment_mode import OFF, ON
from teatree.ops.models import SmokeRunScore
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_trigger
from teatree.smoke.smoke_followup import SmokeFollowUpScanner
from teatree.smoke.smoke_short_tier import BUDGET_SECONDS, LOST_RUNNER
from teatree.smoke.smoke_ticket import MARKER, SMOKE_LABEL
from teatree.smoke.worker_probes import SMOKE_RUN_KEY
from teatree.ticket_intake import intake_start_gate
from teatree.utils.url_slug import issue_url_forms
from tests._git_repo import make_git_repo, run_git
from tests.factories import TEST_ADEQUACY

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("private_forge_projects", "smoke_filing_allowed")]

_COMMIT = "0123456789ab" + "c" * 28
_IMAGE = f"registry.gitlab.com/example-group/tooling/example-factory:{_COMMIT}"
_OLD_URL = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/900"


class Forge:
    forge = "gitlab"

    def __init__(self, *open_runs: str) -> None:
        self.issues: list[dict[str, object]] = [
            {
                "web_url": f"{_OLD_URL[:-3]}{900 + number}",
                "description": f"{MARKER} {run}\n\nthe checks",
                "labels": [SMOKE_LABEL],
            }
            for number, run in enumerate(open_runs)
        ]
        self.created: list[dict[str, object]] = []
        self.closed: list[str] = []

    def search_open_issues(self, *, query: str, **_: object) -> list[dict[str, object]]:
        return [issue for issue in self.issues if query in str(issue["description"])]

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, object]:
        issue = {"web_url": f"https://gitlab.com/{repo}/-/work_items/{950 + len(self.created)}"}
        self.created.append({"title": title, "description": body, "labels": labels, **issue})
        self.issues.append({"description": body, "labels": labels, **issue})
        return issue

    def close(self, *, issue_url: str, close: IssueClose, **_: object) -> None:
        assert close.reason is IssueCloseReason.NOT_PLANNED
        self.closed.append(issue_url)
        self.issues = [issue for issue in self.issues if issue["web_url"] != issue_url]


def _scan(forge: Forge, *, image: str = _IMAGE) -> list[tuple[str, StartSource]]:
    started: list[tuple[str, StartSource]] = []

    def record(url: str, *, approved_by: str, source: StartSource) -> None:
        assert approved_by
        started.append((url, source))

    with (
        patch.dict("os.environ", {smoke_trigger.RUNNING_IMAGE_ENV: image}),
        patch.object(smoke_trigger, "start_issue", side_effect=record),
        patch.object(smoke_trigger, "close_with_rationale", side_effect=forge.close),
    ):
        SmokeFollowUpScanner(host=forge, overlay_name=FACTORY_OVERLAY, read_rubric=str).scan()
    return started


class TestSmokeTrigger:
    @pytest.fixture(autouse=True)
    def _the_factory_opens_issues_on_its_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(AUTOMATIC_ISSUES_SETTING, ON)

    def test_where_the_factory_opens_no_issue_on_its_own_no_run_is_filed_started_or_closed(self) -> None:
        forge = Forge()

        with patch.dict("os.environ", {AUTOMATIC_ISSUES_SETTING: OFF}):
            started = _scan(forge)

        assert (forge.created, forge.closed, started) == ([], [], [])

    def test_a_new_version_files_one_run_named_after_it_and_starts_it_with_no_card(self) -> None:
        forge = Forge()

        started = _scan(forge)
        started_again = _scan(forge)

        [filed] = forge.created
        assert f"-{_COMMIT[:12]}" in str(filed["description"]).splitlines()[0]
        assert SMOKE_LABEL in filed["labels"]
        assert started == [(filed["web_url"], StartSource.SMOKE_RUN)]
        assert started_again == []

    def test_a_new_version_runs_the_short_tier_once_and_a_failed_step_files_its_ticket_as_started_after_a_deploy(
        self,
    ) -> None:
        forge = Forge()

        with patch.dict(BUDGET_SECONDS, {LOST_RUNNER: 0.0}):
            _scan(forge)
            _scan(forge)

        [run, fix] = forge.created
        assert str(run["title"]) != str(fix["title"])
        assert str(fix["title"]).endswith(f"({LOST_RUNNER})")
        assert f"-short-{_COMMIT[:12]}/{LOST_RUNNER}" in str(fix["description"]).splitlines()[0]
        assert "started after a deploy" in str(fix["description"])

    def test_earlier_open_runs_are_closed_before_the_new_one_is_filed(self) -> None:
        forge = Forge("smoke-vm-box-20261124", "smoke-vm-box-20261128-aaaaaaaaaaaa", "smoke-kube-box-20261128")

        _scan(forge)

        assert len(forge.closed) == 2
        assert [run for run in map(str, (issue["description"] for issue in forge.issues)) if "kube-box" in run]
        assert len(forge.created) == 1

    def test_a_version_that_already_had_its_run_files_nothing(self) -> None:
        Ticket.objects.create(
            overlay=FACTORY_OVERLAY,
            role=Ticket.Role.AUTHOR,
            issue_url=_OLD_URL,
            state=Ticket.State.WORK_STARTED,
            extra={SMOKE_RUN_KEY: f"smoke-vm-box-20261129-{_COMMIT[:12]}"},
        )
        forge = Forge()

        assert _scan(forge) == []
        assert forge.created == []

    @pytest.mark.parametrize("evidence", ["open issue", "ticket", "score"])
    def test_another_box_running_the_same_version_does_not_replace_this_boxes_smoke(self, evidence: str) -> None:
        foreign = f"smoke-vm-box-east-20261129-{_COMMIT[:12]}"
        forge = Forge(foreign) if evidence == "open issue" else Forge()
        if evidence == "ticket":
            Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=_OLD_URL, extra={SMOKE_RUN_KEY: foreign})
        if evidence == "score":
            SmokeRunScore.objects.create(
                run=foreign,
                instance="vm-box-east",
                score=99,
                verdict="pass",
                checks=1,
                efficiency=1,
                stability=1,
                autonomy=1,
                delivery=1,
            )
        started = _scan(forge)
        assert len(started) == 1
        assert _scan(forge) == []
        assert forge.closed == []

    def test_upgrading_leaves_an_older_run_for_a_box_with_a_shared_name_prefix_open(self) -> None:
        forge = Forge("smoke-vm-box-east-20261128-aaaaaaaaaaaa", "smoke-vm-box-20261128")
        own_url = str(forge.issues[1]["web_url"])
        assert len(_scan(forge)) == 1
        assert forge.closed == [own_url]

    @pytest.mark.parametrize("image", ["", "example-factory-headless:latest", "registry.example/example-factory:main"])
    def test_an_image_that_names_no_commit_starts_nothing(self, image: str) -> None:
        forge = Forge("smoke-vm-box-20261124")

        assert _scan(forge, image=image) == []
        assert forge.created == []
        assert forge.closed == []

    @pytest.mark.real_start_gate
    def test_through_the_real_start_gate_the_run_is_approved_as_a_smoke_run_and_asks_no_card(self) -> None:
        forge = Forge()

        with (
            patch.dict("os.environ", {smoke_trigger.RUNNING_IMAGE_ENV: _IMAGE}),
            patch.object(smoke_trigger, "close_with_rationale", side_effect=forge.close),
            patch("teatree.ticket_intake.standing_start.read_issue", return_value={"labels": [SMOKE_LABEL]}),
            patch.object(intake_start_gate, "close_issue_not_planned", return_value=""),
        ):
            SmokeFollowUpScanner(host=forge, overlay_name=FACTORY_OVERLAY, read_rubric=str).scan()

        [filed] = forge.created
        ticket = Ticket.objects.get(issue_url=issue_url_forms(filed["web_url"])[0])
        assert ticket.repos == [declared_repos().factory_repo]
        approval = start_approval(ticket)
        assert approval is not None
        assert approval["source"] == StartSource.SMOKE_RUN
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()
        assert not DeferredQuestion.objects.exists()

    def test_an_existing_smoke_run_recovers_the_repository_its_verified_issue_was_filed_in(
        self, tmp_path: Path
    ) -> None:
        repo = declared_repos().factory_repo
        ticket = Ticket.objects.create(issue_url=_OLD_URL, overlay=FACTORY_OVERLAY, state=Ticket.State.WORK_STARTED)
        approve_start(ticket, by="smoke test", source=StartSource.SMOKE_RUN)
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="planning"), phase="planning"
        )
        task.claim(claimed_by="worker")
        origin = make_git_repo(tmp_path / "origin")
        checkout = tmp_path / repo
        run_git(tmp_path, "clone", origin.as_uri(), str(checkout))
        Worktree.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            repo_path=repo,
            branch="main",
            extra={"worktree_path": str(checkout)},
        )
        assert not ticket.repos

        remote = f"https://gitlab.com/{declared_repos().factory_project}.git"
        with patch("teatree.utils.git_remote_ops.remote_url", return_value=remote):
            attempt = record_result_envelope(
                task,
                {
                    "plan_text": "The smoke plan",
                    "base_sha": run_git(checkout, "rev-parse", "HEAD"),
                    "adequacy": TEST_ADEQUACY,
                    "repos": [repo],
                },
            )

        ticket.refresh_from_db()
        assert attempt.error == ""
        assert ticket.repos == [repo]
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert PlanArtifact.objects.filter(ticket=ticket).exists()
