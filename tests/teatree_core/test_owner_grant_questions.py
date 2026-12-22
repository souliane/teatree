"""An owner-only question row, and the verb that answers it as the owner, under an owner grant."""

import json
from io import StringIO

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command

from teatree.core.gates.gate_escape_request import request_owner_escape
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.owner_decision import OWNER_ANSWER_ROUTE, OWNER_GRANT_ROUTE
from teatree.core.models import DeferredQuestion, OwnerGrant, OwnerGrantUse
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from teatree.mcp.server import build_server
from tests._owner_grant_kit import CARD, SLACK_SOURCE, widest_grant

pytestmark = pytest.mark.django_db


def _owner_row() -> DeferredQuestion:
    return DeferredQuestion.record("Can I ship the rollout?", card=CARD, composed=True)


def _grant_on(row: DeferredQuestion, *, gates: tuple[str, ...] = ("owner_question",), found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="yes, ship it",
        source=SLACK_SOURCE,
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=gates, subject=f"question:{row.pk}"),
        witness=GrantWitness(quote_found=found),
    )


def _answer_over_mcp(row: DeferredQuestion) -> dict[str, object]:
    result = async_to_sync(build_server().call_tool)("question_answer", {"question_id": row.pk, "text": "go ahead"})
    return json.loads(result.content[0].text)


class TestAnOwnerOnlyQuestionRow:
    def test_questions_answer_resolves_it_under_a_covering_grant_with_the_grant_as_the_source(self) -> None:
        row = _owner_row()
        grant = _grant_on(row)

        call_command("questions", "answer", str(row.pk), "go ahead")

        row.refresh_from_db()
        audit = DeferredQuestionAudit.objects.get(question=row)
        use = OwnerGrantUse.objects.get()
        assert (row.answer_text, audit.resolver_id, use.grant_id, use.gate) == (  # ty: ignore[unresolved-attribute]
            "go ahead",
            f"grant:{grant.pk}",
            grant.pk,
            "owner_question",
        )
        assert "owner grant" in audit.note
        assert "yes, ship it" in audit.note

    def test_questions_answer_leaves_it_pending_and_names_the_grant_route_when_none_covers_it(self) -> None:
        row = _owner_row()
        err = StringIO()

        with pytest.raises(SystemExit) as refusal:
            call_command("questions", "answer", str(row.pk), "go ahead", stderr=err)

        row.refresh_from_db()
        assert (refusal.value.code, row.is_pending) == (2, True)
        assert OWNER_GRANT_ROUTE in err.getvalue()

    def test_a_grant_on_another_card_does_not_resolve_it(self) -> None:
        row = _owner_row()
        _grant_on(_owner_row())

        with pytest.raises(SystemExit):
            call_command("questions", "answer", str(row.pk), "go ahead", stderr=StringIO())

        row.refresh_from_db()
        assert row.is_pending

    def test_the_mcp_question_answer_tool_resolves_it_under_a_covering_grant(self) -> None:
        row = _owner_row()
        grant = _grant_on(row)

        result = _answer_over_mcp(row)

        row.refresh_from_db()
        assert (result["ok"], row.is_pending) == (True, False)
        assert DeferredQuestionAudit.objects.get(question=row).resolver_id == f"grant:{grant.pk}"

    def test_the_mcp_question_answer_tool_refuses_it_with_the_grant_route_when_none_covers_it(self) -> None:
        row = _owner_row()

        result = _answer_over_mcp(row)

        row.refresh_from_db()
        assert (result["ok"], row.is_pending) == (False, True)
        assert OWNER_ANSWER_ROUTE in str(result["refused"])


class TestTheOwnerOnlyVerbAnswerAsOwner:
    @pytest.fixture(autouse=True)
    def _from_a_dispatched_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_DISPATCHED_AGENT", "1")

    def test_it_resolves_the_card_under_a_covering_grant(self) -> None:
        row = _owner_row()
        grant = _grant_on(row)

        call_command("questions", "answer-as-owner", str(row.pk), "go ahead")

        row.refresh_from_db()
        assert row.is_pending is False
        assert DeferredQuestionAudit.objects.get(question=row).resolver_id == f"grant:{grant.pk}"

    def test_it_refuses_the_agent_and_names_the_grant_route_when_none_covers_the_card(self) -> None:
        row = _owner_row()
        err = StringIO()

        with pytest.raises(SystemExit) as refusal:
            call_command("questions", "answer-as-owner", str(row.pk), "go ahead", stderr=err)

        row.refresh_from_db()
        assert (refusal.value.code, row.is_pending) == (2, True)
        assert OWNER_GRANT_ROUTE in err.getvalue()


def _escape_card(excerpt: str = "gh pr merge 5 --squash") -> DeferredQuestion:
    scope = EscapeScope(
        gate="out_of_band_merge",
        reason="the owner ordered the merge",
        actor="agent:grant-session",
        subject="/work/checkout",
        head="a" * 40,
        action_digest="b" * 64,
        session_id="grant-session",
        call_id="call-1",
        excerpt=excerpt,
    )
    return request_owner_escape(scope)


class TestAHumanOnlyEscapeCard:
    def test_questions_answer_resolves_it_under_a_covering_grant_with_the_grant_as_the_source(self) -> None:
        row = _escape_card()
        grant = widest_grant()

        call_command("questions", "answer", str(row.pk), "Approve")

        row.refresh_from_db()
        audit = DeferredQuestionAudit.objects.get(question=row)
        use = OwnerGrantUse.objects.get()
        assert (row.is_pending, audit.action, audit.resolver_id) == (False, "carried_out", f"grant:{grant.pk}")
        assert (use.grant_id, use.gate, use.subject) == (grant.pk, "out_of_band_merge", "/work/checkout")  # ty: ignore[unresolved-attribute]
        assert DeferredQuestion.objects.awaiting_action_outcome().count() == 0

    def test_questions_answer_leaves_it_pending_and_names_the_grant_route_when_none_covers_it(self) -> None:
        row = _escape_card()
        err = StringIO()

        with pytest.raises(SystemExit) as refusal:
            call_command("questions", "answer", str(row.pk), "Approve", stderr=err)

        row.refresh_from_db()
        assert (refusal.value.code, row.is_pending) == (2, True)
        assert OWNER_GRANT_ROUTE in err.getvalue()

    def test_a_grant_never_passes_an_escape_for_a_carve_out_command(self) -> None:
        row = _escape_card("git push --force origin main")
        widest_grant()

        with pytest.raises(SystemExit):
            call_command("questions", "answer", str(row.pk), "Approve", stderr=StringIO())

        row.refresh_from_db()
        assert (row.is_pending, OwnerGrantUse.objects.count()) == (True, 0)

    def test_a_decline_is_not_turned_into_an_approval_by_a_grant(self) -> None:
        row = _escape_card()
        widest_grant()

        with pytest.raises(SystemExit):
            call_command("questions", "answer", str(row.pk), "Decline", stderr=StringIO())

        row.refresh_from_db()
        assert (row.is_pending, OwnerGrantUse.objects.count()) == (True, 0)
