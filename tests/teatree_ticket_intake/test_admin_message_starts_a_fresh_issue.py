"""An admin's Slack message that links an issue intake scans starts it even before any ticket exists."""

import ast
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import teatree
from teatree.core.answering.admin_message_start import ROUTE, StartStatus
from teatree.core.models import SessionCommand, Task, Ticket
from teatree.core.models.ticket_start_record import StartSource, start_approval
from teatree.ticket_intake import intake_start_gate as gate
from tests._owner_channel import OWNER_SLACK_ID
from tests._start_card_kit import start_card
from tests.factories import SessionFactory, TaskFactory
from tests.teatree_mcp.test_ticket_start import CHANNEL, _ChatCase

pytestmark = [pytest.mark.real_start_gate, pytest.mark.usefixtures("factory_scene")]

BILLINGAPI_ISSUE = "https://gitlab.com/example-group/tooling/billingapi/-/issues/{}"
UNSCANNED_ISSUE = "https://gitlab.com/team/repo/-/issues/{}"


@pytest.fixture(autouse=True)
def _intake_reads_nothing_live() -> Iterator[None]:
    with patch.object(gate, "close_issue_not_planned", return_value=""):
        yield


class TestAFreshIssueStartsFromTheAdminsLink(_ChatCase):
    def _start(self, text: str, tickets: list[str], *, user: str = OWNER_SLACK_ID) -> tuple[list[dict], str]:
        task, ts = self._message(text, user=user)
        return self._call(self._register(task), tickets, reason="start"), ts

    def test_the_linked_issue_gets_an_author_ticket_an_admin_approval_and_a_planning_task(self) -> None:
        url = BILLINGAPI_ISSUE.format(41)

        outcomes, ts = self._start(f"start {url}", [url])

        [outcome] = outcomes
        assert outcome["status"] == StartStatus.STARTED, outcome
        ticket = Ticket.objects.get(issue_url=url)
        assert ticket.role == Ticket.Role.AUTHOR
        assert ticket.state == Ticket.State.WORK_STARTED
        assert start_approval(ticket)["by"] == f"admin-slack:{OWNER_SLACK_ID}:{CHANNEL}:{ts}"
        assert start_approval(ticket)["source"] == StartSource.ADMIN_MESSAGE
        assert ticket.acting_admin == f"slack:{OWNER_SLACK_ID}"
        [planning] = Task.objects.filter(ticket=ticket)
        assert (planning.phase, planning.status) == ("planning", Task.Status.PENDING)
        assert f"TODO-{planning.pk}" in outcome["detail"]

    def test_the_start_card_still_asking_about_the_issue_is_settled_by_the_start(self) -> None:
        url = BILLINGAPI_ISSUE.format(47)
        issue = {"web_url": url, "title": "Export faster", "description": "The export is slow."}
        card = start_card(issue, requester="ana")

        [outcome], _ts = self._start(f"start {url}", [url])

        assert outcome["status"] == StartStatus.STARTED, outcome
        card.refresh_from_db()
        assert not card.is_pending
        assert Task.objects.filter(ticket__issue_url=url, phase="planning").count() == 1

    def test_a_second_call_finds_the_ticket_and_changes_nothing(self) -> None:
        url = BILLINGAPI_ISSUE.format(42)
        task, _ts = self._message(f"start {url}")
        identity = self._register(task)
        self._call(identity, [url])

        [again] = self._call(identity, [url])

        assert again["status"] == StartStatus.ALREADY_STARTED
        assert Ticket.objects.filter(issue_url=url).count() == 1
        assert Task.objects.filter(ticket__issue_url=url).count() == 1

    def test_an_issue_that_has_a_ticket_keeps_the_existing_path(self) -> None:
        url = BILLINGAPI_ISSUE.format(49)
        ticket = Ticket.objects.create(issue_url=url, overlay="t3-teatree", role=Ticket.Role.AUTHOR)

        [outcome], _ts = self._start(f"start {url}", [url])

        assert outcome["status"] == StartStatus.STARTED
        assert Ticket.objects.filter(issue_url=url).get().pk == ticket.pk
        assert start_approval(Ticket.objects.get(pk=ticket.pk))["source"] == StartSource.ADMIN_MESSAGE
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_an_issue_the_admins_words_do_not_link_is_refused_and_nothing_is_created(self) -> None:
        url = BILLINGAPI_ISSUE.format(43)

        [outcome], _ts = self._start("start it please", [url])

        assert outcome["status"] == StartStatus.REFUSED
        assert "give its issue link" in outcome["detail"]
        assert not Ticket.objects.filter(issue_url=url).exists()

    def test_a_bare_number_of_an_issue_without_a_ticket_is_refused(self) -> None:
        [outcome], _ts = self._start("start 44", ["44"])

        assert outcome["status"] == StartStatus.REFUSED
        assert "give its issue link" in outcome["detail"]
        assert not Ticket.objects.filter(issue_url__endswith="/44").exists()

    def test_an_issue_outside_the_scanned_repos_is_refused_and_nothing_is_created(self) -> None:
        url = UNSCANNED_ISSUE.format(45)

        [outcome], _ts = self._start(f"start {url}", [url])

        assert outcome["status"] == StartStatus.REFUSED
        assert "not an issue of a repo intake scans" in outcome["detail"]
        assert not Ticket.objects.filter(issue_url=url).exists()
        assert not Task.objects.filter(phase="planning").exists()


class TestOnlyAnAdminsOwnMessageStartsAFreshIssue(_ChatCase):
    def _refused(self, task: Task, url: str) -> None:
        with pytest.raises(ToolError, match=ROUTE):
            self._call(self._register(task), [url])
        assert not Ticket.objects.filter(issue_url=url).exists()

    def test_the_same_words_answered_for_a_colleague_start_nothing(self) -> None:
        url = BILLINGAPI_ISSUE.format(46)
        task, _ts = self._message(f"start {url}")
        Task.objects.filter(pk=task.pk).update(slack_origin={**task.slack_origin, "asker_level": "colleague"})

        self._refused(task, url)

    def test_an_agent_run_carrying_the_admins_message_starts_nothing(self) -> None:
        url = BILLINGAPI_ISSUE.format(47)
        coordinator, _ts = self._message(f"start {url}")
        own = Ticket.objects.create(
            issue_url=BILLINGAPI_ISSUE.format(48),
            overlay="t3-teatree",
            extra={"slack_answer": coordinator.slack_origin},
        )
        coder = TaskFactory.create(
            ticket=own,
            session=SessionFactory.create(ticket=own, agent_id="coding"),
            phase="coding",
            status=Task.Status.CLAIMED,
        )
        SessionCommand.objects.filter(task=coordinator).update(task=coder)

        self._refused(coder, url)


_TEATREE = Path(teatree.__file__).parent
START_ISSUE_CALLERS = {
    ("ticket_intake/intake_start_gate.py", "_start_now", "StartSource.CARD"),
    ("ticket_intake/intake_start_gate.py", "start_ordered_issue", "source"),
    ("ops/management/commands/intake_skipped.py", "start", "StartSource.TERMINAL"),
    ("seam_default/review_facet.py", "start_linked_issue", "StartSource.ADMIN_MESSAGE"),
    ("smoke/smoke_trigger.py", "start_smoke_run", "StartSource.SMOKE_RUN"),
}


def _calls_in(scope: ast.AST, name: str, module: str, enclosing: str) -> Iterator[tuple[str, str, ast.Call]]:
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, ast.Call) and getattr(child.func, "attr", getattr(child.func, "id", "")) == name:
            yield module, enclosing, child
        inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else enclosing
        yield from _calls_in(child, name, module, inner)


def _calls(name: str) -> list[tuple[str, str, ast.Call]]:
    return [
        found
        for path in _TEATREE.rglob("*.py")
        for found in _calls_in(ast.parse(path.read_text(encoding="utf-8")), name, str(path.relative_to(_TEATREE)), "")
    ]


def test_every_start_of_an_issue_names_the_source_its_approval_records() -> None:
    callers = {
        (module, scope, ",".join(ast.unparse(kw.value) for kw in call.keywords if kw.arg == "source"))
        for module, scope, call in _calls("start_issue")
    }

    assert callers == START_ISSUE_CALLERS, f"an issue starts with an unlisted approval source: {callers}"


def test_the_admin_identity_check_has_one_registration_that_every_settings_module_runs() -> None:
    registrations = [
        module
        for module, _scope, call in _calls("register_resolver")
        if call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value == "asker_level"
    ]

    assert registrations == ["core/model_registries.py"]


class TestTheWorkItemsSpellingOfTheLink(_ChatCase):
    WORK_ITEM = "https://gitlab.com/example-group/tooling/billingapi/-/work_items/{}"

    def _start(self, text: str, tickets: list[str]) -> list[dict]:
        task, _ts = self._message(text)
        return self._call(self._register(task), tickets)

    def test_a_fresh_issue_starts_and_a_second_call_finds_its_ticket(self) -> None:
        url = self.WORK_ITEM.format(50)
        task, _ts = self._message(f"start {url}")
        identity = self._register(task)

        [first] = self._call(identity, [url])
        [again] = self._call(identity, [url])

        assert first["status"] == StartStatus.STARTED, first
        assert again["status"] == StartStatus.ALREADY_STARTED, again
        assert Ticket.objects.filter(issue_url=BILLINGAPI_ISSUE.format(50)).count() == 1

    def test_an_existing_ticket_stored_as_an_issue_starts_from_the_work_items_link(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=BILLINGAPI_ISSUE.format(51), overlay="t3-teatree", role=Ticket.Role.AUTHOR
        )
        url = self.WORK_ITEM.format(51)

        [outcome] = self._start(f"start {url}", [url])

        assert outcome["status"] == StartStatus.STARTED, outcome
        assert start_approval(Ticket.objects.get(pk=ticket.pk))["source"] == StartSource.ADMIN_MESSAGE


class TestOnlyALinkOnTheScannedForgeStarts(_ChatCase):
    PATH = "/example-group/tooling/billingapi/-/issues/{}"

    def _start(self, url: str) -> dict:
        task, _ts = self._message(f"start {url}")
        [outcome] = self._call(self._register(task), [url])
        return outcome

    def test_a_link_off_the_configured_forge_is_refused_with_the_reason(self) -> None:
        refused = {
            "https://gitlab.example.org" + self.PATH.format(52): "host 'gitlab.example.org' is not 'gitlab.com'",
            "http://gitlab.com" + self.PATH.format(53): "scheme 'http' is not https",
            "https://x@gitlab.com" + self.PATH.format(54): "it carries user info",
            "https://gitlab.com:8443" + self.PATH.format(55): "port 8443 is not the default",
        }
        task, _ts = self._message("start " + " ".join(refused))

        outcomes = self._call(self._register(task), list(refused))

        for outcome, reason in zip(outcomes, refused.values(), strict=True):
            assert outcome["status"] == StartStatus.REFUSED, outcome
            assert f"not a link on the forge intake scans: {reason}" in outcome["detail"], outcome
        assert not Ticket.objects.filter(issue_url__contains="/billingapi/-/issues/5").exists()

    def test_https_on_the_configured_forge_starts(self) -> None:
        assert self._start("https://gitlab.com" + self.PATH.format(56))["status"] == StartStatus.STARTED

    def test_a_merge_request_link_and_a_repo_key_with_no_ticket_are_refused(self) -> None:
        mr = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/57"
        key = "example-group/tooling/billingapi#58"
        task, _ts = self._message(f"start {mr} and {key}")

        outcomes = self._call(self._register(task), [mr, key])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.REFUSED, StartStatus.REFUSED]
        assert all("give its issue link" in outcome["detail"] for outcome in outcomes)
        assert not Ticket.objects.filter(issue_url__in=[mr, BILLINGAPI_ISSUE.format(58)]).exists()
