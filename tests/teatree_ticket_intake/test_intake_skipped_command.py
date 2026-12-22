import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models import ImplementedIssueMarker, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.ticket_start_record import StartSource, start_approval
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake import intake_start_gate as gate
from teatree.utils.env import RUN_TASK_ENV
from tests._intake_kit import BILLINGAPI, factory_scanner
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._start_card_kit import start_card
from tests._start_gate import at_a_terminal

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_SLACK = DeferredQuestion.ResolvedVia.SLACK
_AUDIT = "teatree.dash.audit"


@pytest.fixture(autouse=True)
def _no_forge_close() -> Iterator[None]:
    with patch("teatree.ticket_intake.intake_start_gate.close_issue_not_planned", return_value=""):
        yield


@pytest.fixture(autouse=True)
def _operators_and_room_to_claim(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    monkeypatch.setenv(RUN_TASK_ENV, "4242")
    with patch("teatree.core.admission.measured_runtime.recorded_count", return_value=3):
        yield


def _url(iid: int) -> str:
    return f"https://gitlab.com/example-group/tooling/billingapi/-/issues/{iid}"


def _issue(iid: int) -> dict:
    return {
        "web_url": _url(iid),
        "title": f"Export button does nothing {iid}",
        "description": "The export button on the report page does nothing in Safari. Steps are below.",
        "state": "opened",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-02T00:00:00Z",
        "author": {"username": _BOT},
        "labels": ["backend"],
    }


def _start_cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=gate.START_PREFIX).order_by("pk"))


def _skipped_by_the_owner(iid: int = 1) -> DeferredQuestion:
    card = start_card(_issue(iid), requester=_BOT)
    assert card.apply_answer("never", resolved_via=_SLACK) is not None
    assert gate.apply_answers() == 1
    card.refresh_from_db()
    return card


def _run(*args: str) -> str:
    out = io.StringIO()
    call_command("intake_skipped", *args, stdout=out)
    return out.getvalue()


def _listed() -> list[dict]:
    return json.loads(_run("skipped", "--json"))


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == _AUDIT]


class TestTheSkippedList:
    def test_an_issue_the_owner_skipped_is_listed_with_its_title_and_skip_time(self) -> None:
        card = _skipped_by_the_owner()

        [row] = _listed()
        text = _run("skipped")

        assert row["url"] == _url(1)
        assert row["title"].startswith("Export button does nothing")
        assert row["requester"] == _BOT
        assert row["skipped_at"] == card.evidence[gate.SKIPPED_AT_KEY]
        assert row["question_id"] == card.pk
        assert row["age"]
        assert _url(1) in text
        assert "Export button does nothing 1" in text
        assert "skipped" in text

    def test_an_empty_list_says_so(self) -> None:
        assert _listed() == []
        assert "no skipped" in _run("skipped")

    def test_a_declined_marker_from_another_writer_is_not_listed(self) -> None:
        ImplementedIssueMarker.objects.create(
            issue_url=_url(1), overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DECLINED
        )
        ticket = Ticket.objects.create(issue_url=_url(2), overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)
        ImplementedIssueMarker.objects.create(
            issue_url=_url(2), overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DECLINED, ticket=ticket
        )
        _skipped_by_the_owner(1)
        _skipped_by_the_owner(2)

        assert _listed() == []
        assert gate.skipped_start_proposals() == []


class TestStartingASkippedIssue:
    def test_start_creates_the_ticket_and_one_planning_task_without_a_card(self) -> None:
        _skipped_by_the_owner()
        cards_before = DeferredQuestion.objects.count()

        out = _run("start", _url(1))

        ticket = Ticket.objects.get(issue_url=_url(1))
        assert ticket.role == Ticket.Role.AUTHOR
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1
        assert Task.objects.filter(ticket=ticket).count() == 1
        assert DeferredQuestion.objects.count() == cards_before
        assert _listed() == []
        assert _url(1) in out
        marker = ImplementedIssueMarker.objects.get(issue_url=_url(1))
        assert marker.state != ImplementedIssueMarker.State.DECLINED

    def test_at_a_terminal_a_registered_admin_records_the_start_approval(self) -> None:
        _skipped_by_the_owner()

        with at_a_terminal(OWNER):
            _run("start", _url(1))

        approval = start_approval(Ticket.objects.get(issue_url=_url(1)))
        assert approval is not None
        assert approval["by"] == f"operator:{OWNER}"
        assert approval["source"] == StartSource.TERMINAL

    def test_at_a_terminal_anyone_but_a_registered_admin_is_refused_and_nothing_starts(self) -> None:
        _skipped_by_the_owner()

        with at_a_terminal(COLLEAGUE), pytest.raises(CommandError, match=f"{COLLEAGUE} is not a registered admin"):
            _run("start", _url(1))

        assert not Ticket.objects.filter(issue_url=_url(1)).exists()
        assert not Task.objects.exists()

    def test_start_writes_one_audit_line(self, caplog: pytest.LogCaptureFixture) -> None:
        _skipped_by_the_owner()

        with caplog.at_level(logging.INFO, logger=_AUDIT):
            _run("start", _url(1))

        [line] = _audit_lines(caplog)
        assert "actor=task:4242" in line
        assert "action=intake:start " in line
        assert f"target={_url(1)}" in line


@pytest.mark.real_start_gate
class TestAHeadlessStartUnderTheRealGate:
    def test_it_leaves_no_ticket_behind_and_says_none_was_started(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger=_AUDIT), pytest.raises(CommandError, match="no ticket was started"):
            _run("start", _url(7))

        assert not Ticket.objects.filter(issue_url=_url(7)).exists()
        assert not Task.objects.exists()
        [line] = _audit_lines(caplog)
        assert "action=intake:start-failed " in line


class TestRequeueingASkippedIssue:
    def test_requeue_writes_one_audit_line(self, caplog: pytest.LogCaptureFixture) -> None:
        _skipped_by_the_owner()

        with caplog.at_level(logging.INFO, logger=_AUDIT):
            _run("requeue", _url(1))

        [line] = _audit_lines(caplog)
        assert "actor=task:4242" in line
        assert "action=intake:requeue " in line
        assert f"target={_url(1)}" in line

    def test_at_a_terminal_the_audit_actor_is_the_recorded_approver_whatever_the_shell_login_says(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        _skipped_by_the_owner()

        with (
            at_a_terminal(OWNER),
            patch.dict("os.environ", {"LOGNAME": "a-borrowed-shell", "USER": "a-borrowed-shell"}),
            caplog.at_level(logging.INFO, logger=_AUDIT),
        ):
            _run("start", _url(1))

        approval = start_approval(Ticket.objects.get(issue_url=_url(1)))
        assert approval is not None
        [line] = _audit_lines(caplog)
        assert f"actor={approval['by']} " in line
        assert approval["by"] == f"operator:{OWNER}"


class TestAMarkerTheOwnerDidNotWrite:
    @pytest.fixture
    def foreign(self) -> ImplementedIssueMarker:
        marker = ImplementedIssueMarker.objects.create(
            issue_url=_url(1), overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DECLINED
        )
        _skipped_by_the_owner()
        return marker

    def test_requeue_refuses_it_and_changes_nothing(
        self, foreign: ImplementedIssueMarker, caplog: pytest.LogCaptureFixture
    ) -> None:
        rows_before = [(row.pk, dict(row.evidence)) for row in _start_cards()]

        with caplog.at_level(logging.INFO, logger=_AUDIT), pytest.raises(CommandError, match="not a skipped"):
            _run("requeue", _url(1))

        foreign.refresh_from_db()
        assert (foreign.state, foreign.ticket) == (ImplementedIssueMarker.State.DECLINED, None)
        assert [(row.pk, dict(row.evidence)) for row in _start_cards()] == rows_before
        assert not Ticket.objects.exists()
        [line] = _audit_lines(caplog)
        assert "action=intake:requeue-refused " in line

    def test_requeue_of_an_issue_that_was_never_skipped_is_refused(self) -> None:
        with pytest.raises(CommandError, match="not a skipped"):
            _run("requeue", _url(9))

        assert not Ticket.objects.exists()

    def test_start_obeys_the_owner_and_leaves_the_marker_as_it_was(self, foreign: ImplementedIssueMarker) -> None:
        _run("start", _url(1))

        foreign.refresh_from_db()
        assert (foreign.state, foreign.ticket) == (ImplementedIssueMarker.State.DECLINED, None)
        assert Task.objects.filter(ticket=Ticket.objects.get(issue_url=_url(1)), phase="planning").count() == 1


class TestStartingAnIssueIntakeNeverProposed:
    def test_start_creates_the_ticket_and_one_planning_task_for_a_never_proposed_issue(self) -> None:
        out = _run("start", _url(9))

        ticket = Ticket.objects.get(issue_url=_url(9))
        assert ticket.role == Ticket.Role.AUTHOR
        assert list(Task.objects.filter(ticket=ticket).values_list("phase", flat=True)) == ["planning"]
        assert not DeferredQuestion.objects.exists()
        assert f"ticket #{ticket.pk}" in out

    def test_start_writes_one_audit_line(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger=_AUDIT):
            _run("start", _url(9))

        [line] = _audit_lines(caplog)
        assert "action=intake:start " in line
        assert f"target={_url(9)}" in line

    def test_an_issue_that_already_has_a_ticket_is_refused_naming_it(self, caplog: pytest.LogCaptureFixture) -> None:
        ticket = Ticket.objects.create(issue_url=_url(9), overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

        with caplog.at_level(logging.INFO, logger=_AUDIT), pytest.raises(CommandError, match=f"ticket #{ticket.pk}"):
            _run("start", _url(9))

        assert Ticket.objects.count() == 1
        assert not Task.objects.exists()
        [line] = _audit_lines(caplog)
        assert "action=intake:start-refused " in line

    @pytest.mark.parametrize("base", ["https://gitlab.example.org", "http://gitlab.com"])
    def test_the_right_path_off_the_scanned_forge_is_refused(self, base: str) -> None:
        url = _url(9).replace("https://gitlab.com", base)

        with pytest.raises(CommandError, match="not a link on the forge intake scans"):
            _run("start", url)

        assert not Ticket.objects.exists()

    @pytest.mark.parametrize(("keyed", "pasted"), [("work_items", "issues"), ("issues", "work_items")])
    def test_a_ticket_keyed_in_the_other_url_form_still_blocks_the_start(self, keyed: str, pasted: str) -> None:
        ticket = Ticket.objects.create(
            issue_url=_url(9).replace("/-/issues/", f"/-/{keyed}/"), overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR
        )

        with pytest.raises(CommandError, match=f"ticket #{ticket.pk}"):
            _run("start", _url(9).replace("/-/issues/", f"/-/{pasted}/") + "/#note_1")

        assert Ticket.objects.count() == 1
        assert not Task.objects.exists()

    @pytest.mark.parametrize("pasted", ["issues", "work_items"])
    def test_the_ticket_is_keyed_in_the_one_canonical_form_whatever_was_pasted(self, pasted: str) -> None:
        _run("start", _url(9).replace("/-/issues/", f"/-/{pasted}/") + "/#note_1")

        assert list(Ticket.objects.values_list("issue_url", flat=True)) == [_url(9)]

    def test_a_skip_proposed_under_the_other_form_is_lifted_by_a_start_in_the_canonical_one(self) -> None:
        issue = _issue(9) | {"web_url": _url(9).replace("/-/issues/", "/-/work_items/")}
        card = start_card(issue, requester=_BOT)
        assert card.apply_answer("never", resolved_via=_SLACK) is not None
        assert gate.apply_answers() == 1

        _run("start", _url(9))

        assert _listed() == []
        assert list(Ticket.objects.values_list("issue_url", flat=True)) == [_url(9)]

    def test_the_other_url_form_has_one_home(self) -> None:
        from teatree.utils.url_slug import issue_url_forms

        assert issue_url_forms(f"{_url(5)}/#note_1") == (_url(5), _url(5).replace("/-/issues/", "/-/work_items/"))
        copies = [
            path.name
            for path in Path(gate.__file__).parents[1].rglob("*.py")
            if '.replace("/-/issues/", "/-/work_items/")' in path.read_text()
        ]
        assert copies == ["url_slug.py"]

    def test_a_skipped_issue_that_already_has_a_ticket_is_refused_and_stays_skipped(self) -> None:
        _skipped_by_the_owner()
        ticket = Ticket.objects.create(issue_url=_url(1), overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

        with pytest.raises(CommandError, match=f"ticket #{ticket.pk}"):
            _run("start", _url(1))

        assert [row["url"] for row in _listed()] == [_url(1)]
        assert not Task.objects.exists()

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.com/example-group/tooling/elsewhere/-/issues/5",
            f"https://gitlab.com/{BILLINGAPI}/-/merge_requests/5",
            "not a url",
        ],
    )
    def test_an_issue_outside_the_repos_intake_scans_is_refused(self, url: str) -> None:
        with pytest.raises(CommandError, match="intake scans"):
            _run("start", url)

        assert not Ticket.objects.exists()
        assert not Task.objects.exists()

    def test_the_repos_an_owner_start_admits_are_the_repos_the_scanner_scans(self) -> None:
        scanned = factory_scanner(limit=3).repo_slugs

        assert scanned
        assert gate._admitted_repo_slugs() == scanned
