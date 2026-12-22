# test-path: cross-cutting — the smoke's reads, filing, start and follow-up on a factory repository on GitHub.
"""A factory repository on GitHub beside a GitLab default host: the smoke reads, files and starts it on GitHub."""

from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_factory import OverlayBackends
from teatree.core.issue_writes.issue_origin import AUTOMATIC_ISSUES_SETTING, asked_by_a_person
from teatree.core.models import Task, Ticket
from teatree.core.models.ticket_start_record import StartSource, start_approval
from teatree.deployment_mode import AUTO_TICKETS_SETTING, ON
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.followup_jobs import factory_followup_scanners
from teatree.seam_default.overlay import DefaultOverlay
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_status
from teatree.smoke.smoke_followup import SmokeFollowUpScanner
from teatree.smoke.smoke_stuck_ticket import file_stuck_ticket
from teatree.smoke.smoke_ticket import MARKER, SMOKE_LABEL, unfiled_reason
from teatree.smoke.smoke_trigger import start_smoke_run
from teatree.ticket_intake import intake_start_gate
from teatree.visibility import hidden_label
from tests._github_factory_kit import GITHUB_FACTORY, Seen, declare_github_factory, repository_seen_by, two_forges
from tests._send_gate import allow_forge_repos
from tests._smoke_host_kit import FakeHost

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("private_forge_projects", "smoke_filing_allowed")]

_RUN = "smoke-box-a-20261214"


class GitHubHost(FakeHost):
    forge = "github"

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, object]:
        url = f"https://github.com/{repo}/issues/{40 + len(self.created)}"
        self.created.append({"repo": repo, "title": title, "body": body, "labels": labels, "html_url": url})
        return {"html_url": url}


def _open_run() -> dict[str, object]:
    return {
        "html_url": f"https://github.com/{GITHUB_FACTORY}/issues/39",
        "labels": [{"name": SMOKE_LABEL}],
        "body": f"{MARKER} {_RUN}",
    }


@pytest.fixture(autouse=True)
def _github_factory(monkeypatch: pytest.MonkeyPatch, smoke_filing_allowed: None) -> None:
    declare_github_factory(monkeypatch)
    allow_forge_repos(declared_repos().factory_project)


class TestTheFactoryRepositoryIsReadOnItsOwnForge:
    def test_an_open_run_is_searched_in_the_github_repository_and_not_on_the_default_host(self) -> None:
        gitlab, github = FakeHost(), GitHubHost(open_issues=[_open_run()])

        with two_forges(gitlab, github):
            refusal = smoke_status.start_refusal()

        assert refusal == f"a smoke run is already open: https://github.com/{GITHUB_FACTORY}/issues/39"
        assert (gitlab.searched, github.searched) == ([], [(GITHUB_FACTORY, MARKER)])

    def test_the_follow_up_scanner_watches_the_factory_repository_with_the_github_host(self) -> None:
        gitlab, github = FakeHost(), GitHubHost()
        backend = OverlayBackends(
            name=FACTORY_OVERLAY, hosts=(gitlab, github), messaging=MagicMock(), overlay=DefaultOverlay()
        )

        scanners = factory_followup_scanners(backend)

        [smoke] = [scanner for scanner in scanners if isinstance(scanner, SmokeFollowUpScanner)]

        assert smoke.host is github

    def test_a_fix_ticket_an_admin_asks_for_is_filed_in_the_github_repository(self) -> None:
        gitlab, github = FakeHost(), GitHubHost()
        stuck = {"run": _RUN, "error": "the model route refused the run", "url": "https://github.com/x/y/issues/1"}

        with two_forges(gitlab, github):
            assert file_stuck_ticket(stuck)

        assert ([issue["repo"] for issue in github.created], gitlab.created) == ([GITHUB_FACTORY], [])


class TestTheRunStartsFromItsGitHubIssue:
    @pytest.mark.real_start_gate
    @pytest.mark.parametrize("listed", ["all", "none"])
    def test_it_is_filed_and_started_there_whatever_intake_may_open(self, listed: str) -> None:
        github = GitHubHost()

        with (
            two_forges(FakeHost(), github),
            patch.dict("os.environ", {AUTOMATIC_ISSUES_SETTING: ON, AUTO_TICKETS_SETTING: listed}),
            patch("teatree.ticket_intake.standing_start.read_issue", return_value={"labels": [{"name": SMOKE_LABEL}]}),
            patch.object(intake_start_gate, "close_issue_not_planned", return_value=""),
        ):
            url = start_smoke_run(smoke_status.factory_host(), _RUN, "box-a")

        assert url == f"https://github.com/{GITHUB_FACTORY}/issues/40"
        ticket = Ticket.objects.get(issue_url=url)
        assert start_approval(ticket)["source"] == StartSource.SMOKE_RUN
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()


class TestAPersonalInstanceFilesItsRunWhereOnlyItsPersonSeesIt:
    def test_a_private_github_repository_only_its_person_sees_takes_the_run_and_its_smoke_label(self) -> None:
        with repository_seen_by(Seen()), asked_by_a_person("an admin at the terminal"):
            assert (unfiled_reason(), hidden_label(SMOKE_LABEL, GITHUB_FACTORY)) == ("", False)

    def test_one_a_colleague_also_sees_takes_nothing(self) -> None:
        with repository_seen_by(Seen(("The-Owner", "a-colleague"))), asked_by_a_person("an admin at the terminal"):
            assert "stealth" in unfiled_reason()
