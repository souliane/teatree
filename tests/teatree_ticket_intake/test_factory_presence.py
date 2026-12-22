import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import httpx
import pytest

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import ImplementedIssueMarker, Ticket, UnclaimedIntakeCandidate
from teatree.core.overlay_loader import get_overlay
from teatree.loop.domain_jobs import _global_dispatch_jobs
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake import factory_presence
from teatree.ticket_intake.factory_presence import FactoryPresenceScanner, intake_refusal
from teatree.types import ForgeListing
from tests._factory_label_forge_kit import project_named
from tests._followup_forge_kit import TRACKER
from tests._label_events_kit import registry
from tests._source_activity_kit import factory_logins_declared

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]


@pytest.fixture(autouse=True)
def _owner_alone() -> None:
    registry(OWNER)


BILLINGAPI = "example-group/tooling/billingapi"
FACTORY = "example-group/tooling/example-factory"
PRODUCT = "example-group/example-product"
OURS = "factory::vm-box"
FOREIGN = "factory::casey-mac"
OWNER = "alex.doe"
OWNER_ID = 7
COLLEAGUE = "colleague"
COLLEAGUE_ID = 99
BOT = "the-factory-account"
BOT_ID = 42
_ISSUE_PATH = re.compile(r"^/api/v4/projects/(?P<project>[^/]+)/issues(?:/(?P<iid>\d+))?$")
_TOKENS = {"gitlab_token": "owner-token", "gitlab_factory_bot_token": "bot-token"}
_UNREACHABLE = "[Errno 101] Network is unreachable"
_TIMED_OUT = "The read operation timed out"


def _url(project: str, iid: int, *, kind: str = "issues") -> str:
    return f"https://gitlab.com/{project}/-/{kind}/{iid}"


@dataclass
class FakeGitLab:
    issues: dict[tuple[str, int], dict] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    failing: dict[tuple[str, int | None], int] = field(default_factory=dict)
    unreachable: set[str] = field(default_factory=set)
    timed_out: set[str] = field(default_factory=set)
    users_unreadable: bool = False
    drops_writes: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def add(
        self,
        project: str,
        iid: int,
        *,
        labels: tuple[str, ...] = (),
        assignees: tuple[str, ...] = (),
        state: str = "opened",
    ) -> None:
        self.issues[project, iid] = {
            "iid": iid,
            "state": state,
            "labels": list(labels),
            "assignees": [{"username": name, "id": {OWNER: OWNER_ID, BOT: BOT_ID}.get(name, 99)} for name in assignees],
            "web_url": _url(project, iid),
        }

    def state(self, project: str, iid: int) -> tuple[set[str], list[int]]:
        issue = self.issues[project, iid]
        return set(issue["labels"]), [entry["id"] for entry in issue["assignees"]]

    @property
    def writes(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.method == "PUT"]

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: project_named(request) or self._handle(request))
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().partition("?")[0]
        if path == "/api/v4/users":
            known = request.url.params["username"] == COLLEAGUE and not self.users_unreadable
            return httpx.Response(200, json=[{"id": COLLEAGUE_ID}] if known else [])
        if path == "/api/v4/user":
            return httpx.Response(503) if self.users_unreadable else httpx.Response(200, json={"id": BOT_ID})
        match = _ISSUE_PATH.match(path)
        assert match, f"unexpected request {request.method} {request.url}"
        project = unquote(match["project"])
        if project in self.unreachable:
            raise httpx.ConnectError(_UNREACHABLE, request=request)
        if project in self.timed_out:
            raise httpx.ReadTimeout(_TIMED_OUT, request=request)
        if project in self.unreadable:
            return httpx.Response(500, json={"message": "boom"})
        iid = int(match["iid"]) if match["iid"] is not None else None
        if request.method == "GET" and (status := self.failing.get((project, iid))):
            return httpx.Response(status, json={"message": "failed read"})
        if match["iid"] is None:
            label = request.url.params["labels"]
            listed = [
                issue for (owner, _), issue in self.issues.items() if owner == project and label in issue["labels"]
            ]
            return httpx.Response(200, json=listed)
        issue = self.issues[project, int(match["iid"])]
        if request.method == "PUT" and not self.drops_writes:
            self._apply(issue, json.loads(request.content))
        return httpx.Response(200, json=issue)

    @staticmethod
    def _apply(issue: dict, body: dict) -> None:
        if added := body.get("add_labels"):
            issue["labels"] = [*issue["labels"], added]
        if removed := body.get("remove_labels"):
            issue["labels"] = [label for label in issue["labels"] if label != removed]
        if "assignee_ids" in body:
            issue["assignees"] = [{"id": user_id} for user_id in body["assignee_ids"]]


def _config(**row: object) -> DefaultOverlayConfig:
    registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {"factory_instance_name": "vm-box", **row}}})
    with patch("teatree.config.load_config", return_value=registry):
        return DefaultOverlayConfig(FACTORY_OVERLAY)


def _ticket(url: str, state: str = Ticket.State.WORK_STARTED, *, role: str = Ticket.Role.AUTHOR) -> None:
    Ticket.objects.create(issue_url=url, overlay=FACTORY_OVERLAY, state=state, role=role)


def _marker(url: str, state: str = ImplementedIssueMarker.State.DISPATCHED) -> None:
    ImplementedIssueMarker.objects.create(issue_url=url, overlay=FACTORY_OVERLAY, state=state)


@pytest.fixture
def forge() -> Iterator[FakeGitLab]:
    with patch.object(DefaultOverlayConfig, "_read_secret", side_effect=_TOKENS.__getitem__):
        yield FakeGitLab()


def _scan(forge: FakeGitLab, config: DefaultOverlayConfig | None = None) -> list[ScanSignal]:
    with forge.client() as client:
        return FactoryPresenceScanner(config=config or _config(), client=client).scan()


def _issue(iid: int, *, labels: tuple[str, ...] = ("backend",), assignees: list[object] | None = None) -> dict:
    return {
        "web_url": _url(BILLINGAPI, iid),
        "title": f"issue {iid}",
        "state": "opened",
        "created_at": f"2026-10-{iid:02d}T00:00:00Z",
        "author": {"username": "colleague"},
        "labels": list(labels),
        "assignees": assignees or [],
    }


_INTAKE_CASES = {
    1: _issue(1),
    2: _issue(2, assignees=[{"username": OWNER}]),
    3: _issue(3, labels=(OURS,), assignees=[{"username": BOT}]),
    4: _issue(4, assignees=[{"username": BOT}, {"username": COLLEAGUE}]),
    5: _issue(5, labels=(FOREIGN,), assignees=[{"username": BOT}]),
    6: _issue(6, assignees=[{"username": BOT}]),
    7: _issue(7, labels=("t3-human-only",), assignees=[{"username": BOT}]),
    8: _issue(8, labels=("factory::vm-box", FOREIGN), assignees=[{"username": BOT}]),
}
_TAKEN = {_url(BILLINGAPI, iid) for iid in (3, 6)}
_INTAKE_LOGGER = "teatree.loop.scanners.issue_intake"


def _intake(overlay: str, *, can_claim: bool, box_name: str = "vm-box") -> set[str]:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = [
        issue for issue in _INTAKE_CASES.values() if BOT in {a["username"] for a in issue["assignees"]}
    ]
    scanner = IssueIntakeScanner(
        host=host, overlay_name=overlay, readback_enabled=False, can_claim=can_claim, repo_slugs=(BILLINGAPI,)
    )
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    config = get_overlay(FACTORY_OVERLAY).config
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        patch.object(config, "factory_instance_name", box_name),
        factory_logins_declared({"gitlab.com": [BOT]}),
    ):
        signals = scanner.scan()
    if can_claim:
        return {signal.payload["url"] for signal in signals}
    return set(UnclaimedIntakeCandidate.objects.filter(overlay=overlay).values_list("issue_url", flat=True))


class TestFactoryPresence:
    def test_every_working_issue_gets_the_label_and_none_is_assigned(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1)
        forge.add(FACTORY, 2, assignees=("carol",))
        forge.add(FACTORY, 3, labels=("backend",))
        _ticket(_url(BILLINGAPI, 1))
        _marker(_url(FACTORY, 2))
        _ticket(_url(FACTORY, 3, kind="work_items"), Ticket.State.REVIEW_REQUESTED)

        _scan(forge)

        assert forge.state(BILLINGAPI, 1) == ({OURS}, [])
        assert forge.state(FACTORY, 2) == ({OURS}, [99])
        assert forge.state(FACTORY, 3) == ({"backend", OURS}, [])

    def test_tickets_that_are_not_factory_work_are_never_read_or_written(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 4)
        forge.add(BILLINGAPI, 5)
        _ticket(_url(PRODUCT, 9))
        _ticket(_url(BILLINGAPI, 4), Ticket.State.NOT_STARTED)
        _ticket(_url(BILLINGAPI, 5), role=Ticket.Role.REVIEWER)

        _scan(forge)

        assert forge.writes == []
        assert not any("example-product" in str(request.url) for request in forge.requests)

    def test_a_closed_issue_is_not_labelled(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1, state="closed")
        _ticket(_url(BILLINGAPI, 1))

        _scan(forge)

        assert forge.writes == []

    def test_an_issue_still_gets_the_label_while_the_factory_account_cannot_be_read(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1)
        forge.users_unreadable = True
        _ticket(_url(BILLINGAPI, 1))

        _scan(forge)

        assert forge.state(BILLINGAPI, 1) == ({OURS}, [])

    def test_a_write_gitlab_does_not_confirm_is_reported(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1)
        forge.add(BILLINGAPI, 3, labels=(OURS,))
        forge.add(FACTORY, 2, labels=(OURS,))
        forge.drops_writes = True
        _ticket(_url(BILLINGAPI, 1))
        _ticket(_url(BILLINGAPI, 3))
        _ticket(_url(FACTORY, 2), Ticket.State.MERGED)

        signals = _scan(forge)

        assert [signal.kind for signal in signals] == ["factory_presence.unconfirmed"] * 2

    def test_every_request_carries_the_bot_token(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1, labels=(OURS,))
        forge.add(FACTORY, 2)
        _ticket(_url(BILLINGAPI, 1), Ticket.State.MERGED)
        _ticket(_url(FACTORY, 2))

        _scan(forge)

        assert len(forge.writes) == 2
        assert {request.headers["PRIVATE-TOKEN"] for request in forge.requests} == {"bot-token"}

    @pytest.mark.parametrize(
        ("ticket_state", "marker_state", "issue_state"),
        [
            (Ticket.State.MERGED, None, "opened"),
            (Ticket.State.DELIVERED, None, "closed"),
            (Ticket.State.RETRO_RECORDED, None, "opened"),
            (Ticket.State.IGNORED, None, "opened"),
            (Ticket.State.WORK_STARTED, ImplementedIssueMarker.State.ABANDONED, "opened"),
            (Ticket.State.MERGED, ImplementedIssueMarker.State.COMPLETED, "opened"),
            (None, ImplementedIssueMarker.State.COMPLETED, "opened"),
            (Ticket.State.CODED, ImplementedIssueMarker.State.DECLINED, "opened"),
            (None, None, "closed"),
        ],
    )
    def test_released_work_drops_only_its_own_label(
        self, forge: FakeGitLab, ticket_state: str | None, marker_state: str | None, issue_state: str
    ) -> None:
        forge.add(BILLINGAPI, 1, labels=("backend", OURS), assignees=(OWNER,), state=issue_state)
        if ticket_state:
            _ticket(_url(BILLINGAPI, 1), ticket_state)
        if marker_state:
            _marker(_url(BILLINGAPI, 1), marker_state)

        _scan(forge)

        assert forge.state(BILLINGAPI, 1) == ({"backend"}, [OWNER_ID])

    @pytest.mark.parametrize("ticket_state", [None, Ticket.State.NOT_STARTED])
    def test_an_open_issue_the_owner_labelled_with_no_work_on_it_keeps_the_label(
        self, forge: FakeGitLab, ticket_state: str | None
    ) -> None:
        forge.add(BILLINGAPI, 1, labels=("backend", OURS), assignees=(OWNER,))
        if ticket_state:
            _ticket(_url(BILLINGAPI, 1), ticket_state)

        _scan(forge)

        assert forge.writes == []
        assert forge.state(BILLINGAPI, 1) == ({"backend", OURS}, [OWNER_ID])

    def test_a_released_ticket_with_a_live_attempt_marker_keeps_the_label(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1, labels=(OURS,), assignees=(OWNER,))
        _ticket(_url(BILLINGAPI, 1), Ticket.State.MERGED)
        _marker(_url(BILLINGAPI, 1))

        _scan(forge)

        assert forge.writes == []

    def test_a_labelled_working_issue_is_assigned_to_nobody_and_an_assigned_one_is_left_alone(
        self,
        forge: FakeGitLab,
    ) -> None:
        forge.add(BILLINGAPI, 1, labels=(OURS,))
        forge.add(BILLINGAPI, 2, labels=(OURS,), assignees=("carol",))
        forge.add(BILLINGAPI, 3, labels=(OURS,), state="closed")
        _ticket(_url(BILLINGAPI, 1))
        _ticket(_url(BILLINGAPI, 2))
        _ticket(_url(BILLINGAPI, 3))

        _scan(forge)
        forge.requests.clear()
        _scan(forge)

        assert forge.state(BILLINGAPI, 1) == ({OURS}, [])
        assert forge.state(BILLINGAPI, 2) == ({OURS}, [99])
        assert forge.state(BILLINGAPI, 3) == ({OURS}, [])
        assert forge.writes == []

    @pytest.mark.parametrize("operators", [(OWNER,), (OWNER, COLLEAGUE), (COLLEAGUE, OWNER), ("",)])
    def test_an_unassigned_working_issue_stays_unassigned(self, forge: FakeGitLab, operators: tuple[str, ...]) -> None:
        forge.add(BILLINGAPI, 1)
        forge.add(FACTORY, 2, labels=(OURS,))
        _ticket(_url(BILLINGAPI, 1))
        _ticket(_url(FACTORY, 2))

        registry(*operators)

        _scan(forge)

        assert forge.state(BILLINGAPI, 1) == ({OURS}, [])
        assert forge.state(FACTORY, 2) == ({OURS}, [])
        assert not any(request.url.path == "/api/v4/users" for request in forge.requests)

    def test_an_issue_a_second_operator_holds_is_claimed_then_labelled_without_changing_its_assignee(
        self,
        forge: FakeGitLab,
    ) -> None:
        registry(OWNER, COLLEAGUE)
        ImplementedIssueMarker.objects.create(
            issue_url=_url(BILLINGAPI, 4), overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DISPATCHED
        )
        forge.add(BILLINGAPI, 4, labels=("backend",), assignees=(COLLEAGUE,))

        _scan(forge)

        assert forge.state(BILLINGAPI, 4) == ({"backend", OURS}, [COLLEAGUE_ID])
        assert [json.loads(write.content) for write in forge.writes] == [{"add_labels": OURS}]

    def test_a_contested_issue_is_never_labelled_and_the_other_box_keeps_its_label(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1, labels=(FOREIGN,), assignees=(OWNER,))
        forge.add(BILLINGAPI, 2, labels=(FOREIGN,))
        _ticket(_url(BILLINGAPI, 1))

        signals = _scan(forge)

        assert forge.writes == []
        assert [signal.kind for signal in signals] == ["factory_presence.contested"]

    def test_a_second_scan_over_unchanged_state_writes_nothing(self, forge: FakeGitLab) -> None:
        forge.add(BILLINGAPI, 1)
        forge.add(FACTORY, 3, labels=(OURS,))
        _ticket(_url(BILLINGAPI, 1))
        _ticket(_url(FACTORY, 3, kind="work_items"))
        _scan(forge)
        forge.requests.clear()

        _scan(forge)

        assert forge.writes == []

    @pytest.mark.parametrize("name", ["", "Vm-box", "vm box", "-vm-box", "x" * 41])
    def test_without_a_valid_instance_name_nothing_is_sent(self, forge: FakeGitLab, name: str) -> None:
        forge.add(BILLINGAPI, 1, labels=(f"factory::{name}",))
        _ticket(_url(BILLINGAPI, 2))

        _scan(forge, _config(factory_instance_name=name))

        assert forge.requests == []

    def test_a_missing_issue_is_skipped_and_the_rest_of_its_repo_is_synced(
        self, forge: FakeGitLab, caplog: pytest.LogCaptureFixture
    ) -> None:
        forge.failing[FACTORY, 611] = 404
        forge.add(FACTORY, 613)
        forge.add(FACTORY, 614, labels=(OURS,))
        forge.add(FACTORY, 571, labels=(OURS,), state="closed")
        _ticket(_url(FACTORY, 611, kind="work_items"))
        _ticket(_url(FACTORY, 613))
        _ticket(_url(FACTORY, 614))

        _scan(forge)

        assert not any(request.url.path.endswith("/issues/611") for request in forge.writes)
        assert forge.state(FACTORY, 613) == ({OURS}, [])
        assert forge.state(FACTORY, 614) == ({OURS}, [])
        assert forge.state(FACTORY, 571) == (set(), [])
        assert any(
            record.levelno == logging.WARNING and _url(FACTORY, 611) in record.message for record in caplog.records
        )

    @pytest.mark.parametrize(("iid", "status"), [(611, 500), (None, 404)])
    def test_a_failure_other_than_a_missing_issue_still_fails_the_scan(
        self, forge: FakeGitLab, iid: int | None, status: int
    ) -> None:
        forge.failing[FACTORY, iid] = status
        _ticket(_url(FACTORY, 611))

        with pytest.raises(ScannerError, match=FACTORY) as raised:
            _scan(forge)

        assert raised.value.error_class == ScannerErrorClass.UNKNOWN

    def test_a_failed_read_raises_after_the_other_repo_is_synced_and_removes_nothing_there(
        self, forge: FakeGitLab
    ) -> None:
        forge.add(BILLINGAPI, 1, labels=(OURS,))
        forge.add(FACTORY, 2)
        _ticket(_url(BILLINGAPI, 1), Ticket.State.MERGED)
        _ticket(_url(FACTORY, 2))
        forge.unreadable.add(BILLINGAPI)

        with pytest.raises(ScannerError, match=BILLINGAPI):
            _scan(forge)

        assert forge.state(FACTORY, 2) == ({OURS}, [])
        assert forge.state(BILLINGAPI, 1) == ({OURS}, [])

    def test_a_sync_that_failed_on_a_connect_error_and_a_read_timeout_is_a_network_failure(
        self, forge: FakeGitLab
    ) -> None:
        forge.unreachable.add(BILLINGAPI)
        forge.timed_out.add(FACTORY)

        with pytest.raises(ScannerError) as raised:
            _scan(forge)

        assert raised.value.error_class == ScannerErrorClass.NETWORK

    def test_a_sync_that_failed_for_any_other_reason_than_the_connection_keeps_the_unknown_class(
        self,
        forge: FakeGitLab,
    ) -> None:
        forge.unreachable.add(BILLINGAPI)
        forge.unreadable.add(FACTORY)

        with pytest.raises(ScannerError) as raised:
            _scan(forge)

        assert raised.value.error_class == ScannerErrorClass.UNKNOWN

    def test_an_unreachable_repo_beside_one_with_no_bot_credential_keeps_the_unknown_class(
        self, forge: FakeGitLab
    ) -> None:
        forge.unreachable.add(BILLINGAPI)

        with (
            patch.object(
                DefaultOverlayConfig,
                "get_gitlab_token_for_remote",
                side_effect=lambda remote: "" if FACTORY in remote else "bot-token",
            ),
            pytest.raises(ScannerError) as raised,
        ):
            _scan(forge)

        assert raised.value.error_class == ScannerErrorClass.UNKNOWN

    def test_the_dispatch_tick_runs_the_presence_sync_for_the_factory_overlay(self) -> None:
        jobs = [job for job in _global_dispatch_jobs() if isinstance(job.scanner, FactoryPresenceScanner)]

        assert [job.overlay for job in jobs] == [FACTORY_OVERLAY]

    def test_a_repo_with_no_bot_credential_is_never_called_and_names_the_missing_credential(
        self, forge: FakeGitLab
    ) -> None:
        forge.add(BILLINGAPI, 1)
        _ticket(_url(BILLINGAPI, 1))

        with (
            patch.object(
                DefaultOverlayConfig,
                "_read_secret",
                side_effect={**_TOKENS, "gitlab_factory_bot_token": ""}.__getitem__,
            ),
            pytest.raises(ScannerError, match="gitlab_factory_bot_token"),
        ):
            _scan(forge)

        assert forge.requests == []

    def test_factory_intake_takes_only_what_is_assigned_to_the_factory_alone_and_nobody_else_holds(self) -> None:
        assert _intake(FACTORY_OVERLAY, can_claim=True) == _TAKEN

    def test_factory_intake_does_not_record_a_held_issue_as_waiting(self) -> None:
        assert _intake(FACTORY_OVERLAY, can_claim=False) == _TAKEN

    @pytest.mark.parametrize("box_name", ["", "Not Valid"])
    def test_a_box_with_no_valid_name_takes_nothing(self, box_name: str) -> None:
        assert _intake(FACTORY_OVERLAY, can_claim=True, box_name=box_name) == set()

    def test_a_named_box_takes_the_issue_marked_for_it_and_leaves_the_one_marked_for_another(self) -> None:
        taken = _intake(FACTORY_OVERLAY, can_claim=True, box_name="casey-mac")

        assert taken == {_url(BILLINGAPI, 5)}

    @pytest.mark.parametrize("forge_available", [True, False])
    def test_only_eligible_tracker_issues_generate_routing_notices(self, *, forge_available: bool) -> None:
        shipped, qa, other_box, eligible = range(11, 15)
        labels = {qa: ("STATUS::In  Review",), other_box: (FOREIGN,)}
        host = MagicMock(spec=GitLabCodeHost)
        host.list_my_assigned_issues.return_value = [
            {**_issue(iid, labels=labels.get(iid, ()), assignees=[{"username": BOT}]), "web_url": _url(TRACKER, iid)}
            for iid in (shipped, qa, other_box, eligible)
        ]
        host.intake_request_listing.return_value = ForgeListing([], truncated=not forge_available)
        host.list_issue_related_prs.side_effect = lambda *, issue_url: (
            [{"state": "merged", "closes": True, "web_url": _url(BILLINGAPI, 51, kind="merge_requests")}]
            if issue_url == _url(TRACKER, shipped)
            else []
        )
        config = get_overlay(FACTORY_OVERLAY).config
        scanner = IssueIntakeScanner(
            host=host,
            overlay_name=FACTORY_OVERLAY,
            identities=(BOT,),
            exclude_labels=(*config.exclude_labels, "Status::In review"),
            can_claim=False,
        )

        with (
            patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
            patch.object(config, "factory_instance_name", "vm-box"),
            factory_logins_declared({"gitlab.com": [BOT]}),
        ):
            scanner.scan()

        expected = {_url(TRACKER, eligible)} if forge_available else set()
        assert set(IntakeRefusalNotice.objects.values_list("issue_url", flat=True)) == expected

    def test_an_issue_reserved_for_a_person_is_refused_before_any_other_check_and_leaves_no_notice(self) -> None:
        reserved = _issue(10, labels=("t3-human-only", FOREIGN), assignees=[{"username": BOT}])

        assert intake_refusal(reserved, FACTORY_OVERLAY) == "reserved for a human (t3-human-only)"
        assert not IntakeRefusalNotice.objects.exists()

    def test_the_factory_identities_are_the_token_accounts_and_never_a_person(self) -> None:
        with factory_logins_declared({"gitlab.com": [BOT]}):
            identities, projects = factory_presence.factory_assignee_scope()

        assert BOT in identities
        assert OWNER not in identities
        assert projects is None
