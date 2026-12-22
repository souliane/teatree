"""The issue-disposition tick-job builder is scoped to the canonical core overlay.

``_issue_disposition_scanner_for`` returns a scanner ONLY for
:data:`~teatree.loop.job_identity.CORE_OVERLAY_NAME`; otherwise ``None`` (no job
emitted). That scope condition is the whole of the refusal — closing an issue is a
judgement about a backlog and this loop may make it only about repos we own — so the
core backend still emitting one is the control proving it is not a blanket refusal.
"""

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import NEEDS_TRIAGE_LABEL, Ticket
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.loop.dispatch import dispatch
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.scanner_factories import _issue_disposition_scanner_for
from teatree.loop.scanners.issue_disposition import CLOSE_CANDIDATE_KIND, IssueDispositionScanner
from tests.teatree_core.gates._retired_core_registry import (
    OWNED_CHECKOUT_SLUG,
    OWNER_OVERLAY,
    SUCCESSOR_OVERLAY,
    core_checkout_with_remote,
    owner_registered_core_retired,
)

_DEAD_URL = "https://github.com/souliane/teatree/issues/700"
_CORE_REMOTE = "https://github.com/souliane/teatree.git"
_FOREIGN_URL = "https://github.com/other-owner/other-repo/issues/701"


@pytest.fixture(autouse=True)
def _core_runs_from_its_own_clone() -> Iterator[None]:
    """Core runs from a checkout whose ``origin`` is teatree's own repository."""
    with core_checkout_with_remote(_CORE_REMOTE):
        yield


def _backend(name: str = CORE_OVERLAY_NAME) -> OverlayBackends:
    return OverlayBackends(
        name=name,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
    )


def _dead_host() -> CodeHostBackend:
    host = MagicMock(spec=CodeHostBackend)
    host.current_user.return_value = "alice"
    host.list_assigned_issues.return_value = [
        {"web_url": _DEAD_URL, "title": "shipped already", "labels": [NEEDS_TRIAGE_LABEL], "state": "open"}
    ]
    host.search_open_issues.return_value = []
    return host


def _backend_with_host(host: CodeHostBackend, name: str = CORE_OVERLAY_NAME) -> OverlayBackends:
    return OverlayBackends(name=name, hosts=(host,), messaging=None, ready_labels=(), identities=("alice",))


def _owned_backend_with_host(host: CodeHostBackend) -> OverlayBackends:
    overlay = MagicMock()
    overlay.merge_candidate_repo_slugs.return_value = ("souliane/teatree",)
    overlay.get_followup_repos.return_value = []
    overlay.get_workspace_repos.return_value = ["souliane/teatree"]
    return OverlayBackends(
        name=CORE_OVERLAY_NAME,
        hosts=(host,),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
        overlay=overlay,
    )


_OWNED_REMOTE = f"https://github.com/{OWNED_CHECKOUT_SLUG}.git"
_UNOWNED_REMOTE = "https://github.com/acme/unowned.git"


class IssueDispositionScannerWiring(TestCase):
    def test_the_core_backend_builds_the_scanner(self) -> None:
        scanner = _issue_disposition_scanner_for(_backend())
        assert isinstance(scanner, IssueDispositionScanner)
        assert scanner.overlay_name == CORE_OVERLAY_NAME
        assert scanner.identities == ("alice",)
        assert scanner.max_closes_per_tick == 5

    def test_hostless_backend_emits_no_scanner(self) -> None:
        backend = OverlayBackends(name=CORE_OVERLAY_NAME, hosts=(), messaging=None, ready_labels=())
        assert _issue_disposition_scanner_for(backend) is None

    def test_the_domain_slice_emits_exactly_one_scanner(self) -> None:
        jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, _backend())
        assert [job.scanner.name for job in jobs] == ["issue_disposition"]
        assert jobs[0].overlay == CORE_OVERLAY_NAME


class IssueDispositionIsScopedToOwnRepos(TestCase):
    """Closing an issue is a judgement about a backlog, and this loop may only judge our own.

    The rule is posture-independent — "never on shared repos" is as true in ``present`` as
    under an egress forbid — so it is a condition at the scanner factory rather than an
    egress opinion.
    """

    def test_a_non_core_backend_emits_no_scanner(self) -> None:
        assert _issue_disposition_scanner_for(_backend("acme")) is None

    def test_a_non_core_backend_contributes_no_job_to_the_domain_slice(self) -> None:
        assert jobs_for_domain(Domain.ISSUE_DISPOSITION, _backend("acme")) == []

    def test_a_non_core_backend_closes_nothing_even_for_a_genuinely_dead_issue(self) -> None:
        Ticket.objects.create(issue_url=_DEAD_URL, state=Ticket.State.DELIVERED)
        host = _dead_host()
        jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, _backend_with_host(host, "acme"))
        assert [signal for job in jobs for signal in job.scanner.scan()] == []

    def test_the_core_backend_still_emits_one_so_the_scope_is_not_a_blanket_refusal(self) -> None:
        jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, _backend())
        assert [job.overlay for job in jobs] == [CORE_OVERLAY_NAME]

    def test_an_assigned_needs_triage_issue_in_a_foreign_repo_is_not_returned(self) -> None:
        Ticket.objects.create(issue_url=_FOREIGN_URL, state=Ticket.State.DELIVERED)
        host = _dead_host()
        foreign_issue: dict[str, object] = {
            "web_url": _FOREIGN_URL,
            "title": "someone else's shipped issue",
            "labels": [NEEDS_TRIAGE_LABEL],
            "state": "open",
        }

        def assigned_issues(*, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[dict[str, object]]:
            _ = assignee
            return [] if repo_slugs else [foreign_issue]

        host.list_assigned_issues.side_effect = assigned_issues

        with patch("teatree.loop.scanner_factories._core_checkout_slug", return_value="souliane/teatree"):
            jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, _owned_backend_with_host(host))

        assert [signal for job in jobs for signal in job.scanner.scan()] == []
        host.list_assigned_issues.assert_called_once_with(
            assignee="alice",
            repo_slugs=("souliane/teatree",),
        )


class IssueDispositionClosesGenuinelyDeadIssues(TestCase):
    """The core backend emits a close candidate for a genuinely dead issue, and it routes."""

    def setUp(self) -> None:
        Ticket.objects.create(issue_url=_DEAD_URL, state=Ticket.State.DELIVERED)

    def test_a_dead_issue_emits_a_close_candidate_that_routes_to_mechanical(self) -> None:
        host = _dead_host()
        jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, _owned_backend_with_host(host))
        signals = [signal for job in jobs for signal in job.scanner.scan()]
        assert [s.kind for s in signals] == [CLOSE_CANDIDATE_KIND]

        actions = dispatch(signals)
        assert [(a.kind, a.zone) for a in actions] == [("mechanical", "close_dead_issue")]


class ObsoleteEvidenceIsReadFromTheCandidatesOwnClone(TestCase):
    """A referenced path is only evidence about the repo the issue lives in.

    The owned listing spans several repos, so a file missing from ANOTHER repo's clone says
    nothing about this issue, and a repo with no local clone at all cannot be judged — it
    must keep the issue open rather than read every referenced path as gone.
    """

    A_URL_SLUG = "souliane/repo-a"
    B_SLUG = "souliane/repo-b"
    B_URL = "https://github.com/souliane/repo-b/issues/30"

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="disposition_clones_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patcher = patch("teatree.loop.scanner_factories.clone_root", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _clone(self, slug: str, *files: str) -> None:
        clone = self.root / slug
        (clone / ".git").mkdir(parents=True)
        for relative in files:
            (clone / relative).parent.mkdir(parents=True, exist_ok=True)
            (clone / relative).write_text("", encoding="utf-8")

    def _signals(self, referenced: str) -> list[object]:
        host = MagicMock(spec=CodeHostBackend)
        host.current_user.return_value = "alice"
        host.search_open_issues.return_value = []
        host.repo_for_issue_url.side_effect = lambda url: "/".join(url.split("/")[3:5])
        host.list_assigned_issues.return_value = [
            {
                "web_url": self.B_URL,
                "title": "Tidy the parser",
                "body": f"The helper in `{referenced}` is dead.",
                "labels": [NEEDS_TRIAGE_LABEL],
                "state": "open",
            }
        ]
        overlay = MagicMock()
        overlay.merge_candidate_repo_slugs.return_value = (self.A_URL_SLUG, self.B_SLUG)
        overlay.get_followup_repos.return_value = []
        overlay.get_workspace_repos.return_value = [self.A_URL_SLUG, self.B_SLUG]
        backend = OverlayBackends(
            name=CORE_OVERLAY_NAME,
            hosts=(host,),
            messaging=None,
            ready_labels=(),
            identities=("alice",),
            overlay=overlay,
        )
        jobs = jobs_for_domain(Domain.ISSUE_DISPOSITION, backend)
        return [signal.payload.get("reason") for job in jobs for signal in job.scanner.scan()]

    def test_an_issue_in_a_repo_with_no_local_clone_stays_open(self) -> None:
        self._clone(self.A_URL_SLUG)

        assert self._signals("src/parser/helpers.py") == []

    def test_a_path_present_only_in_another_repo_does_not_keep_the_issue_open(self) -> None:
        self._clone(self.A_URL_SLUG, "src/parser/helpers.py")
        self._clone(self.B_SLUG)

        assert self._signals("src/parser/helpers.py") == ["obsolete"]

    def test_a_path_present_in_its_own_clone_keeps_the_issue_open(self) -> None:
        self._clone(self.A_URL_SLUG)
        self._clone(self.B_SLUG, "src/parser/helpers.py")

        assert self._signals("src/parser/helpers.py") == []


class IssueDispositionFollowsTheCoreOwner(TestCase):
    def test_the_overlay_owning_the_checkout_gets_the_scanner_once_core_is_retired(self) -> None:
        with owner_registered_core_retired(), core_checkout_with_remote(_OWNED_REMOTE):
            owner_scanner = _issue_disposition_scanner_for(_backend(OWNER_OVERLAY))
            other_scanner = _issue_disposition_scanner_for(_backend(SUCCESSOR_OVERLAY))
        assert isinstance(owner_scanner, IssueDispositionScanner)
        assert owner_scanner.overlay_name == OWNER_OVERLAY
        assert other_scanner is None

    def test_no_backend_gets_the_scanner_when_a_retired_core_has_no_owner(self) -> None:
        with owner_registered_core_retired(), core_checkout_with_remote(_UNOWNED_REMOTE):
            scanners = [_issue_disposition_scanner_for(_backend(name)) for name in (OWNER_OVERLAY, SUCCESSOR_OVERLAY)]
        assert scanners == [None, None]
