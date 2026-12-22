"""Intake never reports a queue it could not READ as a queue that is EMPTY.

The case: a wedged gpg keybox made every ``pass`` read hang, so the GitLab
token was unreadable and both discovery queries raised. ``_collect`` swallowed each one,
``_candidate_issues`` returned ``[]``, and the tick reported ``pending: 0`` — identical to
an idle factory.

``ScannerError`` is the seam that already exists for exactly this (its own docstring names
the conflation); the intake scanner simply never raised it.
"""

from dataclasses import dataclass, field

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import IntakeScanCursor, UnclaimedIntakeCandidate, WaitingCandidate
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loop.scanners.issue_intake_discovery import IntakeDiscovery
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from teatree.utils.run import CommandFailedError
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

OWNER = "souliane"
SECOND = "second-identity"


@dataclass
class _BrokenHost:
    """A forge whose every read raises — the shape a missing credential produces; *errors* names an identity's own."""

    error: Exception
    errors: dict[str, Exception] = field(default_factory=dict)
    #: Queries that were attempted, so a test can assert the scanner did not stop early.
    attempts: list[str] = field(default_factory=list)

    def current_user(self) -> str:
        return OWNER

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.attempts.append(f"assigned:{assignee}")
        raise self.errors.get(assignee, self.error)


@dataclass
class _PartlyBrokenHost:
    """One identity's query answers, the other raises: the fault stays isolated."""

    issues: list[RawAPIDict]
    owner_readable: bool = False

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        if assignee == OWNER:
            if self.owner_readable:
                return []
            msg = f"simulated rate limit for {assignee}"
            raise RuntimeError(msg)
        return list(self.issues)


def _scanner(host: CodeHostBackend) -> IssueIntakeScanner:
    return IssueIntakeScanner(
        host=host, overlay_name="t3-teatree", identities=(OWNER,), factory_identities=(OWNER,), readback_enabled=False
    )


def _discovery(host: CodeHostBackend) -> IntakeDiscovery:
    return IntakeDiscovery(host, (OWNER, SECOND), ("acme/widget",), "issue_intake")


class TestEveryDiscoveryQueryFailing(TestCase):
    """A total discovery failure is UNKNOWN, and must never be reported as empty."""

    def test_raises_scanner_error_instead_of_returning_no_signals(self) -> None:
        host = _BrokenHost(error=RuntimeError("reading secret 'gitlab/pat' timed out after 20s"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        assert caught.value.error_class == ScannerErrorClass.AUTH

    def test_the_error_names_the_scanner_and_the_underlying_failure(self) -> None:
        host = _BrokenHost(error=RuntimeError("reading secret 'gitlab/pat' timed out after 20s"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        message = str(caught.value)
        assert "issue_intake" in message
        assert "gitlab/pat" in message

    def test_every_identity_is_still_queried_before_the_failure_is_raised(self) -> None:
        """The verdict is "all of them failed", so all of them must have been tried."""
        host = _BrokenHost(error=RuntimeError("boom"))
        with pytest.raises(ScannerError):
            _discovery(host).candidates()

        assert host.attempts == [f"assigned:{OWNER}", f"assigned:{SECOND}"]

    def test_all_header_rate_limited_queries_report_the_cause_before_the_query_text(self) -> None:
        error = CommandFailedError(
            ["gh", "api", "search/issues?q=" + "x" * 240],
            1,
            "",
            "gh api: HTTP 403: Forbidden resource=search retry-after=45",
        )
        host = _BrokenHost(error=error)

        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        detail = caught.value.detail or ""
        assert caught.value.error_class == ScannerErrorClass.RATE_LIMIT
        assert "retry-after=45" in detail[:200]
        assert "GNUPGHOME" not in detail
        assert f"list_assigned_issues({OWNER})" in detail
        assert host.attempts == [f"assigned:{OWNER}"]

    def test_mixed_rate_limit_and_other_failure_preserves_auth_fallback(self) -> None:
        host = _BrokenHost(
            error=RuntimeError("secondary rate limit"), errors={SECOND: RuntimeError("permission denied")}
        )
        with pytest.raises(ScannerError) as caught:
            _discovery(host).candidates()

        assert caught.value.error_class == ScannerErrorClass.AUTH
        assert "GNUPGHOME" in (caught.value.detail or "")

    def test_mixed_rate_limit_and_network_failures_report_unknown(self) -> None:
        host = _BrokenHost(
            error=RuntimeError("secondary rate limit"),
            errors={SECOND: RuntimeError("dial tcp: network is unreachable")},
        )
        with pytest.raises(ScannerError) as caught:
            _discovery(host).candidates()

        assert caught.value.error_class == ScannerErrorClass.UNKNOWN
        assert "GNUPGHOME" not in (caught.value.detail or "")

    def test_all_network_failures_report_network(self) -> None:
        host = _BrokenHost(error=RuntimeError("dial tcp: network is unreachable"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        assert caught.value.error_class == ScannerErrorClass.NETWORK
        assert "GNUPGHOME" not in (caught.value.detail or "")


class TestTheFailureDetailIsRedacted(TestCase):
    """The detail is DM'd to the owner, so a credential a forge echoed must not ride along."""

    #: Deliberately not credential-shaped — the leak gate blocks a realistic value even in a
    #: fixture, and the redaction keys on the assignment's NAME, never on the value's shape.
    VALUE = "PLACEHOLDER-NOT-A-CREDENTIAL"

    def test_a_credential_in_the_forge_exception_never_reaches_the_detail(self) -> None:
        host = _BrokenHost(error=RuntimeError(f"401 on GET /issues?token={self.VALUE}"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        detail = caught.value.detail or ""
        assert self.VALUE not in detail, f"the DM'd detail carries the credential verbatim: {detail}"
        assert "token=<redacted>" in detail, detail

    def test_an_authorization_header_in_the_forge_exception_is_redacted(self) -> None:
        host = _BrokenHost(error=RuntimeError(f"rejected — Authorization: Bearer {self.VALUE}"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        detail = caught.value.detail or ""
        assert self.VALUE not in detail, f"the DM'd detail carries the credential verbatim: {detail}"
        assert "Authorization: <redacted>" in detail, detail

    def test_an_env_assignment_in_the_forge_exception_is_redacted(self) -> None:
        host = _BrokenHost(error=RuntimeError(f"command failed: GITLAB_TOKEN={self.VALUE} glab api /issues"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        detail = caught.value.detail or ""
        assert self.VALUE not in detail, f"the DM'd detail carries the credential verbatim: {detail}"
        assert "GITLAB_TOKEN=<redacted>" in detail, detail

    def test_the_query_label_still_names_which_read_failed(self) -> None:
        """Redaction strips values, never the diagnosis — an unnamed failure is unactionable."""
        host = _BrokenHost(error=RuntimeError("401 Unauthorized"))
        with pytest.raises(ScannerError) as caught:
            _scanner(host).scan()

        detail = caught.value.detail or ""
        assert f"list_assigned_issues({OWNER})" in detail, detail
        assert "401 Unauthorized" in detail, detail


class TestPartialDiscoveryFailure(TestCase):
    """One failing query must NOT take the tick down — the isolation still holds."""

    def setUp(self) -> None:
        FleetClaimStub().install(self)

    def _check_waiting_inventory(self, issues: list[RawAPIDict]) -> None:
        host = _PartlyBrokenHost(issues=issues)
        scanner = IssueIntakeScanner(
            host=host,
            overlay_name="partial",
            identities=(OWNER,),
            factory_identities=(OWNER, SECOND),
            readback_enabled=False,
            can_claim=False,
        )
        missing = "https://gitlab.com/acme/widget/-/issues/41"
        UnclaimedIntakeCandidate.objects.sync("partial", [WaitingCandidate(issue_url=missing, title="waiting")])
        waiting = UnclaimedIntakeCandidate.objects.filter(overlay="partial")
        visible = {issue["web_url"] for issue in issues}
        scanner.scan()
        assert set(waiting.values_list("issue_url", flat=True)) == {missing, *visible}
        assert IntakeScanCursor.objects.get(overlay="partial").consecutive_incomplete_passes == 1

        host.owner_readable = True
        scanner.scan()
        assert set(waiting.values_list("issue_url", flat=True)) == visible
        assert IntakeScanCursor.objects.get(overlay="partial").consecutive_incomplete_passes == 0

    def test_an_empty_read_from_one_identity_preserves_unseen_waiting_issues(self) -> None:
        self._check_waiting_inventory([])

    def test_a_partial_inventory_updates_visible_work_without_evicting_unseen_waits(self) -> None:
        self._check_waiting_inventory(
            [
                {
                    "web_url": "https://gitlab.com/acme/widget/-/issues/42",
                    "state": "opened",
                    "title": "visible",
                    "author": {"username": OWNER},
                    "assignees": [{"username": SECOND}],
                }
            ]
        )

    def test_a_surviving_query_still_yields_its_candidates(self) -> None:
        issue: RawAPIDict = {
            "web_url": "https://gitlab.com/acme/widget/-/issues/7",
            "state": "opened",
            "title": "a real candidate",
            "labels": [],
            "author": {"username": OWNER},
            "assignees": [{"username": SECOND}],
            "created_at": "2026-08-25T04:52:00Z",
        }
        found = _discovery(_PartlyBrokenHost(issues=[issue])).candidates()

        assert [candidate["web_url"] for candidate in found] == [issue["web_url"]]


class TestGenuinelyEmptyQueue(TestCase):
    """An empty queue that was actually READ stays an ordinary empty result."""

    def test_no_candidates_returns_no_signals_without_raising(self) -> None:
        @dataclass
        class _EmptyHost:
            def current_user(self) -> str:
                return OWNER

            def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
                return []

        assert _scanner(_EmptyHost()).scan() == []
