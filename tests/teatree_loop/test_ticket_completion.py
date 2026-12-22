"""DB-backed tests for ``TicketCompletionScanner`` and its dispatch integration."""

import datetime as dt
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import PullRequest, TicketTransition
from teatree.core.models.ticket import Ticket
from teatree.core.overlay import OverlayBase
from teatree.loop.dispatch import dispatch
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.ticket_completion import TicketCompletionScanner
from teatree.loop.tick import TickReport
from teatree.loop.tick_recovery import _execute_mechanical
from teatree.types import RawAPIDict
from tests.teatree_loop._gitlab_issue_wire import PROJECT_PATH, gitlab_api, tickets


@dataclass
class _Host:
    issues_by_url: dict[str, RawAPIDict] = field(default_factory=dict)
    get_issue_calls: list[str] = field(default_factory=list)

    def current_user(self) -> str:
        return "alice"

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (author, updated_after)
        return []

    def list_review_requested_prs(self, *, reviewer: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (reviewer, updated_after)
        return []

    def list_assigned_issues(self, *, assignee: str) -> list[RawAPIDict]:
        _ = assignee
        return []

    def create_pr(self, spec: Any) -> RawAPIDict:
        _ = spec
        return {}

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        _ = (repo, pr_iid, body)
        return {}

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        _ = (repo, pr_iid, comment_id, body)
        return {}

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return []

    def upload_file(self, *, repo: str, filepath: str) -> RawAPIDict:
        _ = (repo, filepath)
        return {}

    def get_issue(self, issue_url: str) -> RawAPIDict:
        self.get_issue_calls.append(issue_url)
        return self.issues_by_url.get(issue_url, {"error": "not found"})


class _AcmeOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["acme-repo"]

    def get_provision_steps(self, worktree: Any) -> list:
        return []


class _GitLabOverlay(OverlayBase):
    """Overlay that considers an issue done when it has the Status::Done label."""

    def get_repos(self) -> list[str]:
        return ["gitlab-repo"]

    def get_provision_steps(self, worktree: Any) -> list:
        return []

    def is_issue_done(self, issue_data: dict[str, object]) -> bool:
        labels = issue_data.get("labels")
        if not isinstance(labels, list):
            return False
        label_names = []
        for item in labels:
            if isinstance(item, str):
                label_names.append(item)
            elif isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str):
                    label_names.append(name)
        return "Status::Done" in label_names


class TicketCompletionScannerTests(TestCase):
    OVERLAY = "t3-acme"
    URL = "https://example.com/issues/100"

    def _scanner(self, host: _Host, overlay: OverlayBase | None = None) -> TicketCompletionScanner:
        return TicketCompletionScanner(
            overlay=overlay or _AcmeOverlay(),
            overlay_name=self.OVERLAY,
        )

    def _patch_host(self, host: _Host):
        # The scan resolves one host per repository through ``CodeHostsByRepo``, which reads the loader's resolver.
        return patch("teatree.backends.loader.get_code_host_for_url", return_value=host)

    def _ticket(self, *, state: str = Ticket.State.PR_OPENED, url: str | None = None) -> Ticket:
        return Ticket.objects.create(overlay=self.OVERLAY, issue_url=url or self.URL, state=state)

    def test_detects_closed_github_issue(self) -> None:
        self._ticket(state=Ticket.State.PR_OPENED)
        host = _Host(issues_by_url={self.URL: {"state": "closed"}})
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert len(signals) == 1
        assert signals[0].kind == "ticket.completion_detected"

    def test_detects_completed_github_issue(self) -> None:
        self._ticket(state=Ticket.State.REVIEW_REQUESTED)
        host = _Host(issues_by_url={self.URL: {"state": "completed"}})
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert len(signals) == 1

    def test_no_signal_for_open_issue(self) -> None:
        self._ticket(state=Ticket.State.PR_OPENED)
        host = _Host(issues_by_url={self.URL: {"state": "open"}})
        with self._patch_host(host):
            assert self._scanner(host).scan() == []

    def test_only_scans_post_ship_states(self) -> None:
        for state in (
            Ticket.State.NOT_STARTED,
            Ticket.State.WORK_STARTED,
            Ticket.State.CODED,
            Ticket.State.TESTED,
            Ticket.State.SELF_REVIEWED,
            Ticket.State.DELIVERED,
        ):
            Ticket.objects.create(overlay=self.OVERLAY, issue_url=f"{self.URL}/{state}", state=state)
        host = _Host()
        with self._patch_host(host):
            assert self._scanner(host).scan() == []
        assert host.get_issue_calls == []

    def test_scans_shipped_in_review_merged(self) -> None:
        for state in (Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED, Ticket.State.MERGED):
            Ticket.objects.create(
                overlay=self.OVERLAY,
                issue_url=f"{self.URL}/{state}",
                state=state,
            )
        host = _Host(
            issues_by_url={
                f"{self.URL}/{Ticket.State.PR_OPENED}": {"state": "closed"},
                f"{self.URL}/{Ticket.State.REVIEW_REQUESTED}": {"state": "closed"},
                f"{self.URL}/{Ticket.State.MERGED}": {"state": "closed"},
            }
        )
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert len(signals) == 3

    def test_skips_empty_url(self) -> None:
        Ticket.objects.create(overlay=self.OVERLAY, issue_url="", state=Ticket.State.PR_OPENED)
        host = _Host()
        with self._patch_host(host):
            assert self._scanner(host).scan() == []

    def test_handles_error_response(self) -> None:
        self._ticket(state=Ticket.State.PR_OPENED)
        host = _Host(issues_by_url={})
        with self._patch_host(host):
            assert self._scanner(host).scan() == []

    def test_gitlab_overlay_label_based_done(self) -> None:
        self._ticket(state=Ticket.State.REVIEW_REQUESTED)
        host = _Host(
            issues_by_url={
                self.URL: {
                    "state": "opened",
                    "labels": [{"name": "Status::Done"}],
                }
            }
        )
        with self._patch_host(host):
            signals = self._scanner(host, overlay=_GitLabOverlay()).scan()
        assert len(signals) == 1

    def test_gitlab_overlay_not_done_without_label(self) -> None:
        self._ticket(state=Ticket.State.REVIEW_REQUESTED)
        host = _Host(
            issues_by_url={
                self.URL: {
                    "state": "opened",
                    "labels": [{"name": "Workflow:Delta check"}],
                }
            }
        )
        with self._patch_host(host):
            assert self._scanner(host, overlay=_GitLabOverlay()).scan() == []

    def test_filters_by_overlay_name(self) -> None:
        Ticket.objects.create(overlay="other-overlay", issue_url=self.URL, state=Ticket.State.PR_OPENED)
        host = _Host(issues_by_url={self.URL: {"state": "closed"}})
        with self._patch_host(host):
            assert self._scanner(host).scan() == []

    def test_payload_contains_ticket_info(self) -> None:
        ticket = self._ticket(state=Ticket.State.MERGED)
        host = _Host(issues_by_url={self.URL: {"state": "closed"}})
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert signals[0].payload["ticket_id"] == ticket.pk
        assert signals[0].payload["ticket_state"] == "merged"
        assert signals[0].payload["issue_url"] == self.URL

    def test_draft_pr_reopens_instead_of_completing(self) -> None:
        # A completable ticket whose recorded PR is still a DRAFT must reopen,
        # not walk to terminal DELIVERED — even when the upstream issue is done.
        ticket = self._ticket(state=Ticket.State.PR_OPENED)
        ticket.extra = {"prs": {"https://example.com/prs/1": {"draft": True}}}
        ticket.save(update_fields=["extra"])
        host = _Host(issues_by_url={self.URL: {"state": "closed"}})
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert len(signals) == 1
        assert signals[0].kind == "ticket.reopen_needed"
        assert signals[0].payload["ticket_id"] == ticket.pk

    def test_non_draft_pr_completes(self) -> None:
        # A recorded PR that is NOT a draft leaves the completion path intact.
        self._ticket(state=Ticket.State.PR_OPENED)
        ticket = Ticket.objects.get(issue_url=self.URL)
        ticket.extra = {"prs": {"https://example.com/prs/1": {"draft": False}}}
        ticket.save(update_fields=["extra"])
        host = _Host(issues_by_url={self.URL: {"state": "closed"}})
        with self._patch_host(host):
            signals = self._scanner(host).scan()
        assert len(signals) == 1
        assert signals[0].kind == "ticket.completion_detected"


class MergedTicketStaysMergedTests(TestCase):
    """A draft entry in the ``extra['prs']`` cache never reopens a ticket whose merge request merged."""

    OVERLAY = "t3-acme"
    ISSUE = "https://example.com/issues/1051"
    MR = "https://gitlab.com/acme/factory/-/merge_requests/954"

    def _tick(self) -> None:
        with patch("teatree.backends.loader.get_code_host_for_url", return_value=_Host()):
            signals = TicketCompletionScanner(overlay=_AcmeOverlay(), overlay_name=self.OVERLAY).scan()
        report = TickReport(started_at=dt.datetime.now(dt.UTC))
        report.actions = dispatch(signals)
        _execute_mechanical(report)

    def _merged_ticket(self, *, cached_state: str, row_state: str | None) -> Ticket:
        entry = {"url": self.MR, "title": "Draft: refactor", "draft": True, "iid": 954, "state": cached_state}
        ticket = Ticket.objects.create(
            overlay=self.OVERLAY, issue_url=self.ISSUE, state=Ticket.State.MERGED, extra={"prs": {self.MR: entry}}
        )
        if row_state is not None:
            PullRequest.objects.create(ticket=ticket, url=self.MR, repo="acme/factory", iid="954", state=row_state)
        return ticket

    def _assert_stays_merged(self, ticket: Ticket) -> None:
        self._tick()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert not TicketTransition.objects.filter(ticket=ticket, triggered_by="reopen").exists()

    def test_a_cached_merged_draft_does_not_reopen(self) -> None:
        self._assert_stays_merged(self._merged_ticket(cached_state="merged", row_state=PullRequest.State.MERGED))

    def test_a_stale_opened_draft_does_not_reopen_once_its_row_merged(self) -> None:
        self._assert_stays_merged(self._merged_ticket(cached_state="opened", row_state=PullRequest.State.MERGED))

    def test_a_live_draft_still_reopens(self) -> None:
        ticket = self._merged_ticket(cached_state="opened", row_state=PullRequest.State.OPEN)
        self._tick()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED


class TicketCompletionForgeReadTests(TestCase):
    def test_every_ticket_of_one_project_shares_one_project_read_per_scan(self) -> None:
        tickets("t3-wire", Ticket.State.PR_OPENED, 4)
        with gitlab_api(4) as (server, overlay):
            assert TicketCompletionScanner(overlay=overlay, overlay_name="t3-wire").scan() == []

        assert server.paths.count(PROJECT_PATH) == 1
        assert len([path for path in server.paths if "/issues/" in path]) == 4

    def test_a_scan_near_its_deadline_returns_what_it_read(self) -> None:
        for number in range(1, 11):
            Ticket.objects.create(overlay="t3-acme", issue_url=f"https://x/done/{number}", state=Ticket.State.PR_OPENED)
        host = _Host(issues_by_url={f"https://x/done/{n}": {"state": "closed"} for n in range(1, 11)})
        near = iter((False, False, True))

        with (
            patch("teatree.backends.loader.get_code_host_for_url", return_value=host),
            patch("teatree.loop.scanners.ticket_completion.scan_deadline_near", lambda: next(near, True)),
        ):
            signals = TicketCompletionScanner(overlay=_AcmeOverlay(), overlay_name="t3-acme").scan()

        assert (len(signals), len(host.get_issue_calls)) == (2, 2)


class DispatchCompletionTests(TestCase):
    def test_completion_signal_dispatches_to_mechanical(self) -> None:
        signal = ScanSignal(
            kind="ticket.completion_detected",
            summary="Ticket 100 — issue done",
            payload={"ticket_id": 1, "ticket_state": "pr_opened"},
        )
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "mechanical"
        assert actions[0].zone == "ticket_completion"

    def test_completion_payload_propagated(self) -> None:
        payload: dict[str, object] = {"ticket_id": 42, "ticket_state": "review_requested", "issue_url": "http://x"}
        actions = dispatch([ScanSignal(kind="ticket.completion_detected", summary="x", payload=payload)])
        assert actions[0].payload == payload
