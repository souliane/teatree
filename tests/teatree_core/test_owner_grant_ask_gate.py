"""An ask for the owner's sign-off on a merge their recorded words already order is refused, naming the grant."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.core.models import OwnerGrant, OwnerGrantUse, PullRequest
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from tests._merge_chain_fixtures import planned_ticket
from tests._owner_grant_kit import SESSION, SLACK_SOURCE, hook_module, install_in_process_t3, pre_tool_use, widest_grant

pytestmark = pytest.mark.django_db


Ask = Callable[[str], bool]

PR_URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/47"
SIGN_OFF_ASK = f"Do you approve merging substrate PR {PR_URL} with --human-authorize owner?"
WAIVER_ASK = f"Authorize the expedite waiver for substrate PR {PR_URL} so it can merge on pending checks?"


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Ask:
    """A putter returning whether the ask gate refused the question, through the router's deny chokepoint."""
    install_in_process_t3(monkeypatch)
    gate = hook_module(monkeypatch, "standing_grant_ask_gate")

    def put(question: str) -> bool:
        data = {
            "session_id": SESSION,
            "cwd": str(tmp_path),
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": question, "header": "Merge", "options": [{"label": "Yes"}]}]},
            "tool_use_id": "call-1",
            "hook_event_name": "PreToolUse",
        }
        pre_tool_use(monkeypatch, data)
        return gate.handle_block_standing_grant_ask(data)

    return put


def _refusal(capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr().out.strip()
    return json.loads(out)["permissionDecisionReason"] if out else ""


def _grant(subject: str = "", gates: tuple[str, ...] = ("held_file",)) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="merge the AGENTS.md change, yes",
        source=SLACK_SOURCE,
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=gates, subject=subject),
        witness=GrantWitness(quote_found=True),
    )


def _ticket_with_the_pull_request() -> str:
    ticket = planned_ticket()
    PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=PR_URL, repo="example-factory", iid="47")
    return ticket.issue_url


class TestAnAskTheOwnersRecordedWordsAlreadyAnswer:
    def test_a_covering_grant_refuses_the_ask_names_the_grant_and_the_quote_and_passes_nothing(
        self, ask: Ask, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grant = widest_grant()

        refused = ask(SIGN_OFF_ASK)

        reason = _refusal(capsys)
        assert (refused, f"owner grant {grant.pk}" in reason, grant.quote in reason, OwnerGrantUse.objects.count()) == (
            True,
            True,
            True,
            0,
        )

    def test_without_a_grant_the_same_ask_is_allowed(self, ask: Ask) -> None:
        assert ask(SIGN_OFF_ASK) is False

    def test_a_grant_on_the_ticket_of_the_pull_request_refuses_it(self, ask: Ask) -> None:
        _grant(subject=_ticket_with_the_pull_request())

        assert ask(SIGN_OFF_ASK) is True

    def test_a_grant_on_the_pull_request_url_alone_refuses_it_when_no_ticket_holds_the_pull_request(
        self, ask: Ask
    ) -> None:
        _grant(subject=PR_URL)

        assert ask(SIGN_OFF_ASK) is True

    def test_a_grant_on_another_ticket_does_not_refuse_it(self, ask: Ask) -> None:
        _ticket_with_the_pull_request()
        _grant(subject=planned_ticket().issue_url)

        assert ask(SIGN_OFF_ASK) is False

    def test_a_grant_for_other_gates_does_not_refuse_it(self, ask: Ask) -> None:
        _grant(gates=("raw_merge",))

        assert ask(SIGN_OFF_ASK) is False

    def test_a_question_the_phrasing_does_not_cover_still_passes_under_the_widest_grant(self, ask: Ask) -> None:
        widest_grant()

        assert ask(WAIVER_ASK) is False
