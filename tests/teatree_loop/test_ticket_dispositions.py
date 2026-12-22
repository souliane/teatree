"""DB-backed tests for ``TicketDispositionScanner``."""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.errors import IssueNotFoundError
from teatree.core.models.ticket import Ticket
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.ticket_dispositions import TicketDispositionScanner
from teatree.types import RawAPIDict
from tests.teatree_loop._gitlab_issue_wire import PROJECT_PATH, gitlab_api, tickets


@dataclass
class _Host:
    """CodeHostBackend stub keyed on ``issue_url`` for ``get_issue`` lookups."""

    user: str = "alice"
    issues_by_url: dict[str, RawAPIDict] = field(default_factory=dict)
    get_issue_calls: list[str] = field(default_factory=list)
    # URLs in this set raise ``IssueNotFoundError`` (simulates a 404 from the forge).
    not_found_urls: set[str] = field(default_factory=set)
    # URLs in this set raise a generic ``RuntimeError`` (simulates a transient 5xx / timeout).
    transient_error_urls: set[str] = field(default_factory=set)

    def current_user(self) -> str:
        return self.user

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
        if issue_url in self.not_found_urls:
            raise IssueNotFoundError(issue_url)
        if issue_url in self.transient_error_urls:
            msg = "Connection timeout fetching " + issue_url
            raise RuntimeError(msg)
        return self.issues_by_url.get(issue_url, {"error": "not found"})


class TicketDispositionScannerTests(TestCase):
    OVERLAY = "acme"
    URL = "https://example.com/issues/200"

    def _scanner(self, host: _Host, *, ready_labels: tuple[str, ...] = ("ready",)) -> TicketDispositionScanner:
        return TicketDispositionScanner(host=host, ready_labels=ready_labels, overlay_name=self.OVERLAY)

    def _open_ready_issue(self) -> RawAPIDict:
        return {
            "state": "opened",
            "assignees": [{"username": "alice"}],
            "labels": [{"name": "ready"}],
        }

    def _ticket(self, *, state: str = Ticket.State.WORK_STARTED, url: str | None = None) -> Ticket:
        return Ticket.objects.create(overlay=self.OVERLAY, issue_url=url or self.URL, state=state)

    def test_no_signals_when_issue_unchanged(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={self.URL: self._open_ready_issue()})
        assert self._scanner(host).scan() == []

    def test_flags_closed_issue(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "state": "closed"}})
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals] == ["issue_closed"]
        assert signals[0].payload["issue_url"] == self.URL

    def test_flags_unassigned_issue(self) -> None:
        self._ticket()
        host = _Host(
            issues_by_url={self.URL: {**self._open_ready_issue(), "assignees": [{"username": "bob"}]}},
        )
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals] == ["unassigned"]

    def test_unassigned_signal_carries_old_and_new_owners(self) -> None:
        """The renderer needs both sides to show ``from <old> → to <new>``."""
        self._ticket()
        host = _Host(
            issues_by_url={
                self.URL: {**self._open_ready_issue(), "assignees": [{"username": "bob"}, {"username": "carol"}]},
            },
        )
        signal = next(s for s in self._scanner(host).scan() if s.payload["reason"] == "unassigned")
        assert signal.payload["old_owner"] == "alice"  # _Host.current_user()
        assert signal.payload["new_owners"] == ["bob", "carol"]

    def test_non_unassigned_reasons_carry_no_owner_fields(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "labels": [{"name": "blocked"}]}})
        signal = next(s for s in self._scanner(host).scan() if s.payload["reason"] == "label_removed")
        assert "old_owner" not in signal.payload
        assert "new_owners" not in signal.payload

    def test_flags_label_removed(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "labels": [{"name": "blocked"}]}})
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals] == ["label_removed"]

    def test_emits_one_signal_per_reason_when_multiple_apply(self) -> None:
        self._ticket()
        host = _Host(
            issues_by_url={
                self.URL: {
                    "state": "closed",
                    "assignees": [{"username": "bob"}],
                    "labels": [{"name": "blocked"}],
                }
            },
        )
        signals = self._scanner(host).scan()
        reasons = sorted(s.payload["reason"] for s in signals)
        assert reasons == ["issue_closed", "label_removed", "unassigned"]

    def test_flags_closed_issue_on_a_planned_ticket(self) -> None:
        # PLAN_RECORDED was missing from the walked set, so the twelve tickets whose
        # issue the owner closed NOT_PLANNED were re-offered to the coder forever.
        self._ticket(state=Ticket.State.PLAN_RECORDED)
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "state": "closed"}})
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals] == ["issue_closed"]
        assert signals[0].payload["ticket_state"] == Ticket.State.PLAN_RECORDED

    def test_walks_every_pre_ship_state(self) -> None:
        for state in sorted(Ticket.pre_ship_states()):
            Ticket.objects.create(overlay=self.OVERLAY, issue_url=f"{self.URL}/{state}", state=state)
        host = _Host(
            issues_by_url={
                f"{self.URL}/{state}": {**self._open_ready_issue(), "state": "closed"}
                for state in Ticket.pre_ship_states()
            },
        )
        signals = self._scanner(host).scan()
        assert sorted(s.payload["ticket_state"] for s in signals) == sorted(Ticket.pre_ship_states())

    def test_skips_tickets_in_post_pr_states(self) -> None:
        for state in (
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
            Ticket.State.MERGED,
            Ticket.State.DELIVERED,
        ):
            Ticket.objects.create(overlay=self.OVERLAY, issue_url=f"{self.URL}/{state}", state=state)
        host = _Host()  # never queried — tickets filtered out before host call
        assert self._scanner(host).scan() == []
        assert host.get_issue_calls == []

    def test_skips_tickets_with_empty_url(self) -> None:
        Ticket.objects.create(overlay=self.OVERLAY, issue_url="", state=Ticket.State.WORK_STARTED)
        host = _Host()
        assert self._scanner(host).scan() == []
        assert host.get_issue_calls == []

    def test_handles_issue_lookup_error_silently(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={})  # get_issue returns error
        assert self._scanner(host).scan() == []

    def test_does_not_flag_unassigned_when_assignees_empty(self) -> None:
        """An empty assignees list means 'no one' — different from 'reassigned'."""
        self._ticket()
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "assignees": []}})
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals] == []

    def test_skips_label_check_when_ready_labels_empty(self) -> None:
        self._ticket()
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "labels": []}})
        signals = self._scanner(host, ready_labels=()).scan()
        assert signals == []

    def test_filters_by_overlay_name(self) -> None:
        Ticket.objects.create(overlay="other", issue_url=self.URL, state=Ticket.State.WORK_STARTED)
        host = _Host(issues_by_url={self.URL: {**self._open_ready_issue(), "state": "closed"}})
        assert self._scanner(host).scan() == []

    def test_supports_github_login_field(self) -> None:
        """GitHub uses 'login', GitLab uses 'username' — both should work."""
        self._ticket()
        host = _Host(
            issues_by_url={self.URL: {**self._open_ready_issue(), "assignees": [{"login": "alice"}]}},
        )
        assert self._scanner(host).scan() == []  # alice IS assigned, no flag


class TicketDispositionForgeReadTests(TestCase):
    def test_every_ticket_of_one_project_shares_one_project_read_per_scan(self) -> None:
        tickets("t3-wire", Ticket.State.WORK_STARTED, 4)
        with gitlab_api(4) as (server, overlay):
            scanner = TicketDispositionScanner(host=_Host(), overlay=overlay, overlay_name="t3-wire")
            assert scanner.scan() == []

        assert server.paths.count(PROJECT_PATH) == 1
        assert len([path for path in server.paths if "/issues/" in path]) == 4

    def test_a_scan_near_its_deadline_returns_what_it_read(self) -> None:
        urls = [f"https://x/gone/{number}" for number in range(1, 11)]
        for url in urls:
            Ticket.objects.create(overlay="t3-acme", issue_url=url, state=Ticket.State.WORK_STARTED)
        host = _Host(issues_by_url={url: {"state": "closed"} for url in urls})
        near = iter((False, False, True))

        with patch("teatree.loop.scanners.ticket_dispositions.scan_deadline_near", lambda: next(near, True)):
            signals = TicketDispositionScanner(host=host, overlay_name="t3-acme").scan()

        assert (len(signals), len(host.get_issue_calls)) == (2, 2)


class TicketDispositionScannerAliasTests(TestCase):
    """Suppress the ``unassigned`` (reassign) signal when both sides are the same human.

    The operator has multiple identities across platforms (GitHub login,
    GitLab username, internal handle). A reassign between two of those
    aliases is plumbing noise — the human did not actually hand the work
    off. Reassigns crossing the alias boundary (alias → colleague or
    colleague → alias) still render normally.
    """

    OVERLAY = "acme"
    URL = "https://example.com/issues/300"
    ALIASES: tuple[str, ...] = ("alice.work", "souliane", "acme.work")

    def _scanner(
        self,
        host: _Host,
        *,
        aliases: tuple[str, ...] = ALIASES,
    ) -> TicketDispositionScanner:
        return TicketDispositionScanner(
            host=host,
            ready_labels=("ready",),
            overlay_name=self.OVERLAY,
            identity_alias_groups=(aliases,),
        )

    def _ticket(self) -> Ticket:
        return Ticket.objects.create(overlay=self.OVERLAY, issue_url=self.URL, state=Ticket.State.WORK_STARTED)

    def _issue(self, *, assignees: list[dict[str, str]]) -> RawAPIDict:
        return {"state": "opened", "assignees": assignees, "labels": [{"name": "ready"}]}

    def test_alias_to_alias_reassign_is_suppressed(self) -> None:
        """old=alice.work, new=[souliane] with both in aliases → no signal."""
        self._ticket()
        host = _Host(user="alice.work", issues_by_url={self.URL: self._issue(assignees=[{"username": "souliane"}])})
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals if s.payload["reason"] == "unassigned"] == []

    def test_alias_to_multiple_aliases_reassign_is_suppressed(self) -> None:
        """old=alice.work, new=[souliane, acme.work] all in aliases → no signal."""
        self._ticket()
        host = _Host(
            user="alice.work",
            issues_by_url={
                self.URL: self._issue(assignees=[{"username": "souliane"}, {"username": "acme.work"}]),
            },
        )
        signals = self._scanner(host).scan()
        assert [s.payload["reason"] for s in signals if s.payload["reason"] == "unassigned"] == []

    def test_alias_to_colleague_still_renders(self) -> None:
        """old=alice.work (alias), new=[some-colleague] (not alias) → signal kept."""
        self._ticket()
        host = _Host(user="alice.work", issues_by_url={self.URL: self._issue(assignees=[{"username": "colleague"}])})
        signal = next(s for s in self._scanner(host).scan() if s.payload["reason"] == "unassigned")
        assert signal.payload["old_owner"] == "alice.work"
        assert signal.payload["new_owners"] == ["colleague"]

    def test_alias_to_mixed_alias_and_colleague_still_renders(self) -> None:
        """New contains one alias and one colleague → not fully within the alias set → keep the signal."""
        self._ticket()
        host = _Host(
            user="alice.work",
            issues_by_url={self.URL: self._issue(assignees=[{"username": "souliane"}, {"username": "colleague"}])},
        )
        signal = next(s for s in self._scanner(host).scan() if s.payload["reason"] == "unassigned")
        assert signal.payload["new_owners"] == ["souliane", "colleague"]

    def test_non_alias_to_alias_still_renders(self) -> None:
        """A colleague handed work back to the operator — still actionable."""
        self._ticket()
        host = _Host(user="colleague", issues_by_url={self.URL: self._issue(assignees=[{"username": "souliane"}])})
        signal = next(s for s in self._scanner(host).scan() if s.payload["reason"] == "unassigned")
        assert signal.payload["old_owner"] == "colleague"
        assert signal.payload["new_owners"] == ["souliane"]

    def test_empty_aliases_default_keeps_legacy_behaviour(self) -> None:
        """With no aliases configured (default), every reassign still renders."""
        self._ticket()
        host = _Host(user="alice.work", issues_by_url={self.URL: self._issue(assignees=[{"username": "souliane"}])})
        signals = self._scanner(host, aliases=()).scan()
        assert [s.payload["reason"] for s in signals if s.payload["reason"] == "unassigned"] == ["unassigned"]

    def test_suppression_does_not_block_other_reasons(self) -> None:
        """A self-handoff that ALSO has issue_closed must still emit issue_closed."""
        self._ticket()
        host = _Host(
            user="alice.work",
            issues_by_url={
                self.URL: {
                    "state": "closed",
                    "assignees": [{"username": "souliane"}],
                    "labels": [{"name": "ready"}],
                },
            },
        )
        reasons = sorted(s.payload["reason"] for s in self._scanner(host).scan())
        assert reasons == ["issue_closed"]


class _FakeBackend:
    """Minimal :class:`OverlayBackends` stand-in for ``_jobs_for_backend_hosts``.

    Carries the trusted multi-identity operator set on ``identities`` but
    leaves ``overlay`` ``None`` so no explicit ``identity_aliases`` config
    is contributed — exactly the user's deployment shape:
    aliases empty everywhere, only the operator identity set known.
    """

    def __init__(self, host: _Host, *, name: str, identities: tuple[str, ...]) -> None:
        self.name = name
        self.hosts = (host,)
        self.messaging = None
        self.ready_labels: tuple[str, ...] = ("ready",)
        self.exclude_labels: tuple[str, ...] = ()
        self.overlay = None
        self.stale_threshold_days = 3
        self.identities = identities


class TicketDispositionGroupedIdentityTests(TestCase):
    """Configured identity groups suppress same-human handoffs.

    This drives the real
    ``scanner_factories._jobs_for_backend_hosts`` builder → scan → dispatch →
    render pipeline (integration, not a hand-rolled comparator).
    """

    OVERLAY = "t3-teatree"
    URL = "https://github.com/souliane/teatree/issues/900"
    IDENTITIES: tuple[str, ...] = ("acme-gh", "souliane", "acme.work")

    def _disposition_scanner(self, backend: _FakeBackend) -> TicketDispositionScanner:
        from teatree.loop.scanner_factories import _jobs_for_backend_hosts

        with patch(
            "teatree.loop.scanner_host_fanout._identity_alias_groups_for_overlay",
            return_value=(self.IDENTITIES,),
        ):
            jobs = _jobs_for_backend_hosts(backend, self.OVERLAY)
        scanner = next(j.scanner for j in jobs if j.scanner.name == "ticket_dispositions")
        assert isinstance(scanner, TicketDispositionScanner)
        return scanner

    def _render_blob(self, scanner: TicketDispositionScanner) -> str:
        from teatree.loop.dispatch import dispatch
        from teatree.loop.rendering import zones_for

        signals = [
            ScanSignal(kind=s.kind, summary=s.summary, payload={**s.payload, "overlay": self.OVERLAY})
            for s in scanner.scan()
        ]
        zones = zones_for(dispatch(signals), colorize=False)
        return "".join(
            item if isinstance(item, str) else item.text
            for zone in (zones.anchors, zones.action_needed, zones.in_flight)
            for item in zone
        )

    def test_reassign_between_operator_identities_emits_no_reassigned_row(self) -> None:
        """acme-gh → souliane within one group produces no reassigned row."""
        Ticket.objects.create(overlay=self.OVERLAY, issue_url=self.URL, state=Ticket.State.WORK_STARTED)
        host = _Host(
            user="acme-gh",
            issues_by_url={
                self.URL: {
                    "state": "opened",
                    "assignees": [{"login": "acme.work"}],
                    "labels": [{"name": "ready"}],
                },
            },
        )
        backend = _FakeBackend(host, name=self.OVERLAY, identities=self.IDENTITIES)
        blob = self._render_blob(self._disposition_scanner(backend))
        assert "reassigned (from acme-gh → to" not in blob, repr(blob)

    def test_reassign_to_real_colleague_still_renders(self) -> None:
        """acme-gh → colleague outside the group remains actionable."""
        Ticket.objects.create(overlay=self.OVERLAY, issue_url=self.URL, state=Ticket.State.WORK_STARTED)
        host = _Host(
            user="acme-gh",
            issues_by_url={
                self.URL: {
                    "state": "opened",
                    "assignees": [{"login": "real-colleague"}],
                    "labels": [{"name": "ready"}],
                },
            },
        )
        backend = _FakeBackend(host, name=self.OVERLAY, identities=self.IDENTITIES)
        blob = self._render_blob(self._disposition_scanner(backend))
        assert "reassigned (from acme-gh → to real-colleague):" in blob, repr(blob)

    def test_builder_passes_configured_group_through(self) -> None:
        from teatree.loop.scanner_factories import _jobs_for_backend_hosts

        # An explicit non-empty groups tuple skips the union branch entirely.
        backend = _FakeBackend(_Host(user="acme-gh"), name=self.OVERLAY, identities=("acme-gh",))
        with patch(
            "teatree.loop.scanner_host_fanout._identity_alias_groups_for_overlay",
            return_value=(("explicit", "group"),),
        ):
            jobs = _jobs_for_backend_hosts(backend, self.OVERLAY)
        disposition = next(j.scanner for j in jobs if j.scanner.name == "ticket_dispositions")
        assert isinstance(disposition, TicketDispositionScanner)
        assert disposition.identity_alias_groups == (("explicit", "group"),)


class TicketDispositionRemoteMissingTests(TestCase):
    """Scanner must stop re-fetching tickets whose remote issue returned HTTP 404.

    Two branches are both tested:

    404 branch: ``IssueNotFoundError`` from the host sets ``ticket.remote_missing``
    to ``True`` on first scan, and the ticket is excluded from the next scan
    (``get_issue`` is NOT called again).

    Transient branch: a generic ``RuntimeError`` (simulating 5xx / timeout) leaves
    ``ticket.remote_missing`` ``False``, and the ticket IS re-fetched on the next scan.

    The anti-vacuous guarantee: reverting the ``IssueNotFoundError`` catch in the scanner
    makes the 404-branch test go RED; reverting the ``remote_missing`` filter in
    ``_candidate_tickets`` makes the re-fetch assertions go RED.
    """

    OVERLAY = "acme"
    URL_404 = "https://example.com/issues/404"
    URL_TRANSIENT = "https://example.com/issues/500"

    def _scanner(self, host: _Host) -> TicketDispositionScanner:
        return TicketDispositionScanner(host=host, ready_labels=(), overlay_name=self.OVERLAY)

    def test_404_sets_remote_missing_and_ticket_is_not_refetched(self) -> None:
        """A definitive 404 marks the ticket and stops future fetches."""
        ticket = Ticket.objects.create(overlay=self.OVERLAY, issue_url=self.URL_404, state=Ticket.State.WORK_STARTED)
        host = _Host(not_found_urls={self.URL_404})

        # First scan — should mark the ticket remote_missing.
        self._scanner(host).scan()

        ticket.refresh_from_db()
        assert ticket.remote_missing is True, "ticket.remote_missing should be True after a 404"
        assert host.get_issue_calls == [self.URL_404], "get_issue should be called exactly once (on first scan)"

        # Second scan — remote_missing ticket must be excluded from _candidate_tickets.
        host.get_issue_calls.clear()
        self._scanner(host).scan()
        assert host.get_issue_calls == [], "get_issue must NOT be called again for a remote_missing ticket"

    def test_transient_error_leaves_remote_missing_false_and_ticket_is_retried(self) -> None:
        """A transient 5xx / timeout must NOT mark the ticket; it is retried next tick."""
        ticket = Ticket.objects.create(
            overlay=self.OVERLAY, issue_url=self.URL_TRANSIENT, state=Ticket.State.WORK_STARTED
        )
        host = _Host(transient_error_urls={self.URL_TRANSIENT})

        # First scan — transient error; ticket must NOT be marked remote_missing.
        self._scanner(host).scan()

        ticket.refresh_from_db()
        assert ticket.remote_missing is False, "ticket.remote_missing must stay False after a transient error"
        assert host.get_issue_calls == [self.URL_TRANSIENT], "get_issue should be called once on first scan"

        # Second scan — ticket must be retried (get_issue called again).
        host.get_issue_calls.clear()
        self._scanner(host).scan()
        assert host.get_issue_calls == [self.URL_TRANSIENT], "get_issue must be called again after a transient error"
