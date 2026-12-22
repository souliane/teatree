"""``FACTORY_AUTO_TICKETS`` lists the loops that may open a ticket nobody named; a person's own paths never ask it."""

import ast
import io
import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.db import transaction

import teatree
from teatree import auto_tickets
from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.backends.gitlab.sync_issues import fetch_assigned_issues
from teatree.core.answering.admin_message_start import StartStatus
from teatree.core.backend_protocols import PrOpenState
from teatree.core.intake.auto_ticket import synthetic_branch_ticket
from teatree.core.management.commands._workspace.ticket_intake import locked_get_or_create_ticket
from teatree.core.models import ImplementedIssueMarker, PullRequest, ReviewAssignment, ReviewIntent, Task, Ticket
from teatree.core.models.dream_umbrella import ensure_umbrella_ticket
from teatree.core.models.ticket_start_record import StartSource, start_approval
from teatree.deployment_mode import AUTO_TICKETS_SETTING, MODE_SETTING
from teatree.loop.dispatch import DispatchAction
from teatree.loop.dispatch_tables import AGENT_BY_KIND
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.docs_refresh import DocsRefreshScanner
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loops.directive_loop.tick import run_tick
from teatree.merge_gates import renovate_fix
from teatree.ticket_intake import intake_start_gate
from teatree.types import SyncResult
from tests._ansi import strip_ansi
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests._owner_channel import OWNER_SLACK_ID
from tests._pr_open_state_stub import pr_open_state
from tests.teatree_core.sync._overlays import (
    _MR_WITH_ISSUE,
    _MR_WITHOUT_ISSUE,
    SyncOverlay,
    _make_mock_client,
    _patch_overlay,
)
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub
from tests.teatree_loop.scanners.test_issue_intake_assignment import ADMIN_ALIAS, BOT, REPO, _Forge, _issue, _url
from tests.teatree_mcp.test_ticket_start import _ChatCase

SOURCE = Path(teatree.__file__).parent
PERSONAL = {MODE_SETTING: "personal"}
HELD = {**PERSONAL, AUTO_TICKETS_SETTING: "none"}
ISSUE = "https://gitlab.com/team/repo/-/issues/7"


@pytest.fixture(autouse=True)
def _nothing_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (MODE_SETTING, AUTO_TICKETS_SETTING):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auto_tickets, "_refusal_logged_at", {})


def _set(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def _only(source: AutoSource) -> dict[str, str]:
    return {AUTO_TICKETS_SETTING: source.value}


def _another_than(source: AutoSource) -> AutoSource:
    return next(other for other in AutoSource if other is not source)


@pytest.mark.parametrize(
    ("env", "allowed"),
    [
        ({}, set(AutoSource)),
        ({AUTO_TICKETS_SETTING: " \t"}, set(AutoSource)),
        (PERSONAL, set(AutoSource)),
        ({**PERSONAL, AUTO_TICKETS_SETTING: "  "}, set(AutoSource)),
        ({AUTO_TICKETS_SETTING: "none"}, set()),
        (HELD, set()),
        ({AUTO_TICKETS_SETTING: "all"}, set(AutoSource)),
        ({**PERSONAL, AUTO_TICKETS_SETTING: " all "}, set(AutoSource)),
        ({AUTO_TICKETS_SETTING: " intake , own_mr "}, {AutoSource.INTAKE, AutoSource.OWN_MR}),
        (
            {**PERSONAL, AUTO_TICKETS_SETTING: "intake,own_mr,reviewer"},
            {AutoSource.INTAKE, AutoSource.OWN_MR, AutoSource.REVIEWER},
        ),
    ],
)
def test_every_source_may_open_a_row_in_either_mode_unless_the_setting_lists_sources(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], allowed: set[AutoSource]
) -> None:
    _set(monkeypatch, env)

    assert {source for source in AutoSource if can_auto_create(source)} == allowed


def test_a_misspelled_source_stops_the_asker_instead_of_opening_or_refusing_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(monkeypatch, {AUTO_TICKETS_SETTING: "intake,own-mr"})

    with pytest.raises(ValueError, match="own-mr"):
        can_auto_create(AutoSource.INTAKE)


def test_a_refusal_is_said_once_per_source_and_window_and_an_allowed_source_says_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _set(monkeypatch, {AUTO_TICKETS_SETTING: AutoSource.OWN_MR.value})
    with (
        caplog.at_level(logging.INFO, logger=auto_tickets.logger.name),
        patch.object(auto_tickets, "monotonic", side_effect=[1000.0, 1100.0, 1100.0, 1400.0, 1400.0]),
    ):
        can_auto_create(AutoSource.INTAKE)
        can_auto_create(AutoSource.INTAKE)
        can_auto_create(AutoSource.REVIEWER)
        can_auto_create(AutoSource.INTAKE)
        can_auto_create(AutoSource.OWN_MR)

    entries = [record.args for record in caplog.records if record.name == auto_tickets.logger.name]
    assert entries == [
        (source, AUTO_TICKETS_SETTING) for source in (AutoSource.INTAKE, AutoSource.REVIEWER, AutoSource.INTAKE)
    ]


type _Opening = tuple[DispatchAction, str]


def _intake(n: int) -> _Opening:
    url, zone = f"https://gitlab.com/team/repo/-/issues/{n}", AGENT_BY_KIND["issue_intake.admitted"]
    return DispatchAction(kind="agent", zone=zone, detail="start", payload={"issue_url": url, "auto_start": True}), url


def _red_card(n: int) -> _Opening:
    zone = AGENT_BY_KIND["red_card.signal"]
    return DispatchAction(kind="agent", zone=zone, detail="red", payload={"row_id": n}), f"redcard://signal/{n}"


def _own_red_merge_request(n: int) -> _Opening:
    url = f"https://gitlab.com/team/repo/-/merge_requests/{n}"
    raw = owners_listing(branch=f"owner/fix-{n}", head="a" * 40)
    payload = {"pr_url": url, "fix_kind": "ci_red", "head_sha": "a" * 40, "raw": raw}
    return DispatchAction(kind="agent", zone="t3:debug", detail="ci red", payload=payload), url


def _skill_drift(n: int) -> _Opening:
    payload = {"repo": "tools", "file_path": f"skill{n}.md"}
    action = DispatchAction(kind="agent", zone="t3:coder", detail="drift", payload=payload)
    return action, f"skill-drift://tools/skill{n}.md"


def _inbound_question(n: int) -> _Opening:
    return DispatchAction(kind="agent", zone="t3:answerer", detail="q", payload={"event_id": n}), f"answer://event/{n}"


def _review_request(n: int = 42) -> _Opening:
    url = f"https://example.com/owner/repo/pull/{n}"
    payload = {"url": url, "head_sha": "abc123", "previous_sha": "", "overlay": "acme"}
    return DispatchAction(kind="agent", zone="t3:reviewer", detail="review", payload=payload), url


LOOP_ROWS = [
    pytest.param(_intake, AutoSource.INTAKE, id="intake"),
    pytest.param(_own_red_merge_request, AutoSource.OWN_MR, id="own_mr"),
    pytest.param(_review_request, AutoSource.REVIEWER, id="reviewer"),
    pytest.param(_red_card, AutoSource.CORRECTION, id="red_card"),
    pytest.param(_skill_drift, AutoSource.CORRECTION, id="skill_drift"),
    pytest.param(_inbound_question, AutoSource.CORRECTION, id="answerer"),
]


def _persist(action: DispatchAction) -> dict[str, str]:
    errors: dict[str, str] = {}
    with (
        pr_open_state(PrOpenState.OPEN),
        patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
        patch("teatree.loop.fix_dispatch._live_head", return_value=str(action.payload.get("head_sha") or "")),
    ):
        persist_agent_actions([action], errors=errors)
    return errors


@pytest.fixture
def _owners_merge_requests_in_scope() -> Iterator[None]:
    with owners_merge_requests_in_scope("team/repo"):
        yield


@pytest.mark.django_db
class TestWhatEachLoopMayOpen:
    @pytest.mark.usefixtures("_owners_merge_requests_in_scope")
    @pytest.mark.parametrize(("opening", "source"), LOOP_ROWS)
    def test_a_loop_opens_a_row_only_for_a_listed_source_and_refusing_is_a_clean_outcome(
        self, monkeypatch: pytest.MonkeyPatch, opening: Callable[[int], _Opening], source: AutoSource
    ) -> None:
        refused = [HELD, {AUTO_TICKETS_SETTING: "none"}, {**PERSONAL, **_only(_another_than(source))}]
        opened = [_only(source), {**PERSONAL, **_only(source)}, {}, PERSONAL]

        for n, env in enumerate([*refused, *opened], start=100):
            action, url = opening(n)
            for name in (MODE_SETTING, AUTO_TICKETS_SETTING):
                monkeypatch.delenv(name, raising=False)
            _set(monkeypatch, env)
            errors = _persist(action)
            if env in refused:
                assert errors == {}, env
            assert Ticket.objects.filter(issue_url=url).exists() is (env in opened), env

    def test_a_row_that_already_exists_is_served_whatever_the_instance_allows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        action, url = _review_request()
        Ticket.objects.create(issue_url=url, overlay="acme", role=Ticket.Role.REVIEWER)
        asked = ReviewIntent(mr_url=url, user_id="U1", channel="C1", slack_ts="1.0", trigger="mention")
        ReviewAssignment.record(asked)
        _set(monkeypatch, HELD)
        with pr_open_state(PrOpenState.OPEN):
            [task] = persist_agent_actions([action])

        assert task.phase == "reviewing"
        assert Ticket.objects.count() == 1

    @pytest.mark.parametrize(("own_merge_request", "source"), [(True, AutoSource.OWN_MR), (False, AutoSource.RENOVATE)])
    def test_the_review_dispatcher_opens_a_reviewer_row_only_for_a_listed_source(
        self, monkeypatch: pytest.MonkeyPatch, *, own_merge_request: bool, source: AutoSource
    ) -> None:
        def armed(n: int) -> bool:
            url = f"https://gitlab.com/team/repo/-/merge_requests/{n}"
            AutoReviewTaskDispatcher(own_merge_request=own_merge_request).enqueue(
                slug="team/repo", pr_id=n, head_sha="a" * 40, pr_url=url, overlay="acme"
            )
            return Ticket.objects.filter(issue_url=url).exists()

        _set(monkeypatch, HELD)
        assert not armed(1)
        monkeypatch.setenv(AUTO_TICKETS_SETTING, _another_than(source).value)
        assert not armed(2)
        monkeypatch.setenv(AUTO_TICKETS_SETTING, source.value)
        assert armed(3)

    def test_a_merge_request_a_started_ticket_delivers_keeps_its_review_row_while_own_mr_is_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        delivered, unowned = (f"https://gitlab.com/team/repo/-/merge_requests/{n}" for n in (31, 32))
        delivery = Ticket.objects.create(issue_url=_url(31), overlay="acme", role=Ticket.Role.AUTHOR)
        PullRequest.objects.record_opened(ticket=delivery, url=delivered)
        _set(monkeypatch, HELD)

        for pr_id, url in ((31, delivered), (32, unowned)):
            AutoReviewTaskDispatcher(own_merge_request=True).enqueue(
                slug="team/repo", pr_id=pr_id, head_sha="a" * 40, pr_url=url, overlay="acme"
            )

        assert Ticket.objects.filter(issue_url=delivered).exists()
        assert not Ticket.objects.filter(issue_url=unowned).exists()

    def test_intake_claims_and_dispatches_nothing_unless_its_source_is_listed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fleet = FleetClaimStub()
        forge = _Forge(issues=[_issue(2, assignees=(BOT,)), _issue(3, assignees=(BOT,))])
        scanner = IssueIntakeScanner(
            host=forge,  # type: ignore[arg-type]
            overlay_name="acme",
            identities=(ADMIN_ALIAS,),
            factory_identities=(BOT,),
            repo_slugs=(REPO,),
            max_concurrent=0,
        )

        with patch("teatree.core.fleet.wire.acquire_issue_claim", side_effect=fleet.acquire):
            _set(monkeypatch, {AUTO_TICKETS_SETTING: "none"})
            held = scanner.scan()
            claimed_while_held = (set(fleet.held), ImplementedIssueMarker.objects.count())
            monkeypatch.setenv(AUTO_TICKETS_SETTING, AutoSource.INTAKE.value)
            listed = scanner.scan()

        assert (held, claimed_while_held) == ([], (set(), 0))
        assert sorted(str(signal.payload["url"]) for signal in listed) == [_url(2), _url(3)]

    def test_followup_sync_counts_what_it_would_create_updates_what_exists_and_reports_the_count(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client = _make_mock_client([_MR_WITH_ISSUE, _MR_WITHOUT_ISSUE])
        monkeypatch.setattr("teatree.backends.gitlab.api.GitLabAPI", lambda **_kw: client)
        Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/org/repo/-/issues/100")
        err = io.StringIO()

        with _patch_overlay(SyncOverlay()):
            _set(monkeypatch, HELD)
            held = call_command("followup", "sync", stderr=err)
            rows_after_held = Ticket.objects.count()
            monkeypatch.delenv(MODE_SETTING)
            monkeypatch.setenv(AUTO_TICKETS_SETTING, AutoSource.FOLLOWUP_SYNC.value)
            listed = call_command("followup", "sync")

        assert isinstance(held, dict)
        assert isinstance(listed, dict)
        assert (held["tickets_created"], held["tickets_would_create"], held["tickets_updated"]) == (0, 1, 1)
        assert "tickets_would_create" in strip_ansi(err.getvalue())
        assert (rows_after_held, Ticket.objects.count()) == (1, 2)
        assert (listed["tickets_created"], listed["tickets_would_create"]) == (1, 0)

    def test_the_assigned_issue_sync_counts_a_row_it_would_create_and_still_refreshes_the_ones_it_has(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        new_url, tracked_url = "https://gitlab.com/o/r/-/issues/810", "https://gitlab.com/o/r/-/issues/811"
        Ticket.objects.create(issue_url=tracked_url)
        overlay = MagicMock()
        overlay.intake_assignee_scope.return_value = (("me",), ("o/r",))
        host = MagicMock()
        host.client.base_url = "https://gitlab.com/api/v4"
        host.list_assigned_issues.return_value = [
            {"web_url": new_url, "title": "New request", "assignees": [{"username": "me"}], "board_rank": 0},
            {"web_url": tracked_url, "title": "Known request", "assignees": [{"username": "me"}], "board_rank": 1},
        ]
        host.client.list_assigned_board_issues.return_value = host.list_assigned_issues.return_value
        _set(monkeypatch, HELD)
        refused = SyncResult()

        fetch_assigned_issues(host, refused, overlay=overlay)

        assert (refused.tickets_created, refused.tickets_would_create, refused.tickets_updated) == (0, 1, 1)
        assert not Ticket.objects.filter(issue_url=new_url).exists()

    def test_the_directive_loop_ticks_nothing_unless_its_source_is_listed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set(monkeypatch, HELD)
        held = run_tick()
        assert (held.action, held.reason) == ("idle", "auto_tickets_off")
        monkeypatch.setenv(AUTO_TICKETS_SETTING, AutoSource.DIRECTIVE.value)
        assert run_tick().reason != "auto_tickets_off"

    def test_the_paths_a_person_or_a_checkout_starts_never_ask_the_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set(monkeypatch, {AUTO_TICKETS_SETTING: "asking-would-raise"})

        with transaction.atomic():
            branch_row = synthetic_branch_ticket("topic", repo_name="repo", overlay_name="acme")
            named_row, created = locked_get_or_create_ticket(ISSUE, "", ["repo"], overlay_name="acme")
        umbrella = ensure_umbrella_ticket("https://gitlab.com/team/repo/-/issues/99")

        assert Ticket.objects.filter(pk__in=[branch_row.pk, named_row.pk]).count() == 2
        assert created
        assert umbrella is not None


def test_the_docs_refresh_scan_stops_before_reading_anything_unless_its_source_is_listed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scanner = DocsRefreshScanner(root=tmp_path, overlay_name="acme", host=None)

    _set(monkeypatch, HELD)
    assert scanner.scan() == []
    monkeypatch.setenv(AUTO_TICKETS_SETTING, AutoSource.DOCS_REFRESH.value)
    assert [signal.kind for signal in scanner.scan()] == ["docs_refresh.held"]


def test_a_renovate_merge_request_waits_for_its_source_instead_of_opening_a_fix_or_review_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pr = MagicMock(url="https://gitlab.com/team/repo/-/merge_requests/12")
    checks = MagicMock(return_value="")
    fixing = MagicMock()
    with patch.object(renovate_fix, "fix_round", return_value=fixing) as fix_round:
        _set(monkeypatch, HELD)
        held = renovate_fix.renovate_round(pr, MagicMock(), {}, MagicMock(), checks)
        fix_round.assert_not_called()
        monkeypatch.setenv(AUTO_TICKETS_SETTING, AutoSource.RENOVATE.value)
        listed = renovate_fix.renovate_round(pr, MagicMock(), {}, MagicMock(), checks)

    assert held is not None
    assert (held.kind.rpartition(".")[2], held.payload["mr_url"]) == ("waiting", pr.url)
    assert held.payload["status"] == "no ticket is opened for a Renovate merge request on this instance"
    assert listed is fixing
    fix_round.assert_called_once()


@pytest.mark.real_start_gate
@pytest.mark.usefixtures("on_the_built_in_overlay", "factory_scene")
class TestAnAdminsMessageNamingAnIssueStartsItWhateverIntakeMayOpen(_ChatCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(intake_start_gate, "close_issue_not_planned", return_value=""))

    def _start_with(self, listed: str, number: int) -> None:
        url = f"https://gitlab.com/example-group/tooling/billingapi/-/issues/{number}"
        with patch.dict(os.environ, {MODE_SETTING: "personal", AUTO_TICKETS_SETTING: listed}):
            task, _ts = self._message(f"start {url}", user=OWNER_SLACK_ID)

            [outcome] = self._call(self._register(task), [url])

        assert outcome["status"] == StartStatus.STARTED, outcome
        ticket = Ticket.objects.get(issue_url=url)
        assert (start_approval(ticket) or {})["source"] == StartSource.ADMIN_MESSAGE
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_while_no_source_may_open_anything(self) -> None:
        self._start_with("none", 61)

    def test_while_intake_is_listed(self) -> None:
        self._start_with("intake", 63)


KEPT = {
    ("core/answering/on_behalf_order.py", "start_review"): "the review a person ordered in a DM",
    ("core/answering/work_item_filing.py", "_attach"): "the DM coordinator files what a person asked for",
    ("core/intake/auto_ticket.py", "synthetic_branch_ticket"): "the `auto:<branch>` row of a checkout a person made",
    (
        "core/management/commands/_workspace/ticket_intake.py",
        "locked_get_or_create_ticket",
    ): "`workspace ticket`, which a person runs",
    ("core/models/auto_review_dispatch.py", "AutoReviewDispatch.enqueue"): "primitive; every caller is pinned",
    ("core/models/auto_review_dispatch.py", "AutoReviewDispatch.reviewer_ticket"): "primitive; every caller is pinned",
    ("core/models/dream_umbrella.py", "ensure_umbrella_ticket"): "an ignored host for the dream's gaps, never work",
    ("eval/regression_corpus_predicates.py", "_check_ship_branch_reconcile_renamed"): "an eval fixture",
    ("loop/recovered_repair_halts.py", "recovered_repair_halts"): "an unsaved value object",
    ("loop/scanners/phase_cadence.py", "PhaseCadence.queue_task"): "the standing placeholder row of a loop",
    ("loop/slack_answer/orchestration.py", "standing_conversation"): "the coordinator a person talks to",
    ("ops/models/owner_ask_dispatch.py", "synthetic_ticket"): "the asks a person captured in their own words",
    ("operators/onboarding_smoke.py", "_requester"): "an unsaved value object",
    ("operators/onboarding_smoke.py", "_answering"): "the operators command",
    ("smoke/smoke_short_tier.py", "_lost_runner"): "a row of the short smoke tier, rolled back before it ends",
    ("loop/self_improve/actions.py", "_record_ticket_rows"): "the self-improve filing switch decides it",
}

#: A creation site whose gate is another function: the gate is checked to exist and to ask that source.
GATED_ELSEWHERE = {
    ("core/models/directive_dispatch.py", "synthetic_interpret_ticket"): (
        "loops/directive_loop/tick.py",
        "run_tick",
        AutoSource.DIRECTIVE,
    ),
    ("loops/directive_loop/implement.py", "schedule_directive_implementation"): (
        "loops/directive_loop/tick.py",
        "run_tick",
        AutoSource.DIRECTIVE,
    ),
    ("loop/scanners/docs_refresh.py", "DocsRefreshScanner._queue"): (
        "loop/scanners/docs_refresh.py",
        "DocsRefreshScanner.scan",
        AutoSource.DOCS_REFRESH,
    ),
    ("merge_gates/renovate_fix.py", "started_review_ticket"): (
        "merge_gates/renovate_fix.py",
        "renovate_round",
        AutoSource.RENOVATE,
    ),
    ("merge_gates/renovate_fix.py", "started_fix_ticket"): (
        "merge_gates/renovate_fix.py",
        "renovate_round",
        AutoSource.RENOVATE,
    ),
}

_TICKET_ROW = re.compile(
    r"(^|\.)(Ticket|ticket_model)\.objects\.(create|get_or_create|update_or_create|bulk_create|get_or_create_for_issue)$"
)


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _opens_a_ticket(name: str) -> bool:
    return bool(
        _TICKET_ROW.search(name)
        or name == "Ticket"
        or name.endswith("AutoReviewDispatch.enqueue")
        or name.rpartition(".")[2] == "reviewer_ticket"
    )


@dataclass
class _Sites:
    opens: list[tuple[str, str]] = field(default_factory=list)
    asks: dict[str, set[str]] = field(default_factory=dict)

    def walk(self, node: ast.AST, scope: tuple[str, ...] = ()) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (
                (*scope, child.name)
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                else scope
            )
            if isinstance(child, ast.Call):
                self._record(child, ".".join(scope))
            self.walk(child, inner)

    def _record(self, call: ast.Call, scope: str) -> None:
        name = _dotted(call.func)
        if name.rpartition(".")[2] == "can_auto_create":
            self.asks.setdefault(scope, set()).update(_dotted(argument) for argument in call.args)
        elif _opens_a_ticket(name):
            self.opens.append((scope, name))


def _read(root: Path) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], set[str]]]:
    opens: dict[tuple[str, str], str] = {}
    asks: dict[tuple[str, str], set[str]] = {}
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if "migrations/" in module:
            continue
        sites = _Sites()
        sites.walk(ast.parse(path.read_text(encoding="utf-8")))
        opens.update({(module, scope): name for scope, name in sites.opens})
        asks.update({(module, scope): arguments for scope, arguments in sites.asks.items()})
    return opens, asks


def _unpinned(
    root: Path,
    kept: dict[tuple[str, str], str],
    elsewhere: dict[tuple[str, str], tuple[str, str, AutoSource]],
) -> list[str]:
    opens, asks = _read(root)
    broken = [
        f"{module}:{scope} calls {name} and neither asks can_auto_create nor is pinned"
        for (module, scope), name in opens.items()
        if (module, scope) not in asks and (module, scope) not in kept and (module, scope) not in elsewhere
    ]
    pinned = (*kept, *elsewhere)
    broken += [
        f"{module}:{scope} is pinned but opens nothing" for module, scope in pinned if (module, scope) not in opens
    ]
    broken += [f"{module}:{scope} is pinned but asks itself" for module, scope in pinned if (module, scope) in asks]
    broken += [
        f"{module}:{scope} is gated by {gate_module}:{gate_scope}, which does not ask AutoSource.{source.name}"
        for (module, scope), (gate_module, gate_scope, source) in elsewhere.items()
        if f"AutoSource.{source.name}" not in asks.get((gate_module, gate_scope), set())
    ]
    return broken


def test_no_ticket_row_is_opened_outside_the_reader_a_kept_path_or_a_pinned_gate() -> None:
    assert _unpinned(SOURCE, KEPT, GATED_ELSEWHERE) == []


def test_a_new_creation_site_a_stale_pin_and_a_gate_that_stops_asking_are_each_seen(tmp_path: Path) -> None:
    (tmp_path / "new_loop.py").write_text(
        "def open_it(url):\n    return Ticket.objects.get_or_create(issue_url=url)\n"
        "def asked(url):\n    if can_auto_create(AutoSource.INTAKE):\n"
        "        return Ticket.objects.create(issue_url=url)\n"
        "def kept(url):\n    return Ticket.objects.create(issue_url=url)\n"
        "def gated_by_other(url):\n    return Ticket.objects.create(issue_url=url)\n"
        "def other_gate():\n    return can_auto_create(AutoSource.REVIEWER)\n",
        encoding="utf-8",
    )
    kept = {("new_loop.py", "kept"): "a person's own", ("new_loop.py", "gone"): "was removed"}
    elsewhere = {("new_loop.py", "gated_by_other"): ("new_loop.py", "other_gate", AutoSource.INTAKE)}

    assert _unpinned(tmp_path, kept, elsewhere) == [
        "new_loop.py:open_it calls Ticket.objects.get_or_create and neither asks can_auto_create nor is pinned",
        "new_loop.py:gone is pinned but opens nothing",
        "new_loop.py:gated_by_other is gated by new_loop.py:other_gate, which does not ask AutoSource.INTAKE",
    ]


def test_every_source_is_asked_by_some_creator() -> None:
    asked = {
        node.attr
        for path in SOURCE.rglob("*.py")
        if path.name != "auto_tickets.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and _dotted(node).startswith("AutoSource.")
    }

    assert asked == {source.name for source in AutoSource}
