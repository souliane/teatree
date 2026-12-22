"""The owner's yes to a card records a grant for exactly what the card showed them, read back before the card closes."""

import io
import json
from contextlib import suppress
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from teatree.backends import loader as loader_mod
from teatree.core import notify
from teatree.core import overlay_loader as overlay_loader_mod
from teatree.core.answering.owner_grant_repair import repair_recorded_grants
from teatree.core.answering.owner_grant_scope import card_scope
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import ConfigSetting, DeferredQuestion, OwnerGrant, Session, Ticket
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.operator_identity import verified_identity
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.models.owner_grant import ALL_GATES, GrantScope, GrantWitness, OwnerGrantManager
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.mcp.access import Caller, CallerKind, acting_as
from teatree.mcp.question_answer_tool import question_answer
from teatree.types import AskerLevel
from tests._owner_channel import OWNER_SLACK_ID, tap_on_slack
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_dash.signed_in import signed_in

OWN_TICKET = "https://gitlab.com/org/repo/-/issues/134"
COLLEAGUES_ISSUE = "https://gitlab.com/org/repo/-/issues/73"
ANOTHER_ISSUE = "https://gitlab.com/org/repo/-/issues/77"
ALLOW = "Allow the factory to post"
_NOTE = "The old issue goals are met by the merged change."
_AGENTS_WORDS = "The factory posts the note itself."
_CARD_TS = "1795551000.000100"


@pytest.fixture(autouse=True)
def _the_issue_repo_may_be_written_to() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:org/repo"])


def _card(*, about: CardSubject, action: ActionRequest | None = None, allows_gate: str = "") -> QuestionCard:
    return QuestionCard(
        decision=AdminDecision.CREDENTIALS,
        checked=("The old issue is closed and a colleague filed it.",),
        blocker="Writing on a colleague's issue needs a permission only the owner records.",
        why="The reviewer holds the work until that issue carries the note.",
        options=(
            CardOption(ALLOW, _AGENTS_WORDS, recommended=True),
            CardOption("Do not post", "Nothing is posted."),
        ),
        about=about,
        action=action,
        allows_gate=allows_gate,
    )


def _about(url: str = COLLEAGUES_ISSUE) -> CardSubject:
    return issue_subject(url, "Stale responses in decision loading")


def _asked(card: QuestionCard) -> DeferredQuestion:
    ticket = Ticket.objects.create(issue_url=OWN_TICKET, overlay="demo")
    return DeferredQuestion.record(
        "May the factory post a short evidence note on the issue a colleague filed?",
        dedupe_marker=action_marker(card.action) if card.action else "",
        card=card,
        composed=True,
        task_session=Session.objects.create(ticket=ticket),
    )


def _permission_card(url: str = COLLEAGUES_ISSUE) -> DeferredQuestion:
    return _asked(_card(about=_about(url), allows_gate="raw_issue_write"))


def _both_recommended(card: DeferredQuestion) -> DeferredQuestion:
    both = [{**option.as_dict(), "recommended": True} for option in CardOption.parse_all(card.options_json)]
    DeferredQuestion.objects.filter(pk=card.pk).update(options_json=json.dumps(both))
    card.refresh_from_db()
    return card


def _answered(
    card: DeferredQuestion, *, via: str = DeferredQuestion.ResolvedVia.SLACK, typed_in: TypedIn = TypedIn.CHAT
) -> bool:
    DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel="D0OWNER", slack_ts=_CARD_TS)
    card.refresh_from_db()
    backend = MagicMock()
    backend.user_id = OWNER_SLACK_ID
    bound = BoundAnswer(question=card, answer=ALLOW, answered_by=OWNER_SLACK_ID, via=via, typed_in=typed_in)
    return apply_bound_answer(bound, backend=backend)


def _write_a_note(issue_url: str) -> tuple[MagicMock, str]:
    host = MagicMock()
    host.get_issue.return_value = {
        "web_url": issue_url,
        "description": "Original body.",
        "author": {"username": "a.colleague"},
        "updated_at": "2026-11-24T00:00:00Z",
    }
    host.current_user.return_value = "the.factory"
    host.repo_for_issue_url.return_value = "org/repo"
    host.post_issue_comment.return_value = {"id": 4242}
    err = io.StringIO()
    with (
        patch.object(overlay_loader_mod, "get_all_overlays", return_value={"demo": CommandOverlay()}),
        patch.object(loader_mod, "get_code_host_for_url", return_value=host),
        suppress(SystemExit),
    ):
        call_command("ticket", "comment", issue_url, purpose="evidence", body=_NOTE, stderr=err)
    return host, err.getvalue()


class AYesRecordsExactlyWhatTheCardShowedTest(TestCase):
    def test_a_note_posts_on_the_issue_the_yes_option_showed_and_on_no_other(self) -> None:
        card = _permission_card()
        assert f"Lets me post a note on {COLLEAGUES_ISSUE}" in card.options_json

        assert tap_on_slack(card, ALLOW)

        grant = OwnerGrant.objects.get()
        assert (grant.gates, grant.subject, grant.quote_found) == (["raw_issue_write"], COLLEAGUES_ISSUE, True)
        posted, _ = _write_a_note(COLLEAGUES_ISSUE)
        refused, why = _write_a_note(OWN_TICKET)
        posted.post_issue_comment.assert_called_once()
        refused.post_issue_comment.assert_not_called()
        assert "owner grant naming the raw_issue_write gate" in why

    def test_a_typed_reply_that_answers_the_card_records_the_same_grant(self) -> None:
        assert _answered(_permission_card())

        grant = OwnerGrant.objects.get()
        assert (grant.gates, grant.subject) == (["raw_issue_write"], COLLEAGUES_ISSUE)

    def test_an_answer_that_names_no_signed_in_person_records_nothing(self) -> None:
        assert _answered(_permission_card(), via=DeferredQuestion.ResolvedVia.OPERATOR, typed_in=TypedIn.TOOL)

        assert OwnerGrant.objects.count() == 0

    def test_a_card_that_did_not_show_the_permission_grants_nothing(self) -> None:
        card = _permission_card()
        unshown = card.options_json.replace(f"Lets me post a note on {COLLEAGUES_ISSUE}", _AGENTS_WORDS)
        DeferredQuestion.objects.filter(pk=card.pk).update(options_json=unshown)
        card.refresh_from_db()

        assert tap_on_slack(card, ALLOW)

        assert OwnerGrant.objects.count() == 0

    def test_a_subject_other_than_the_link_shown_grants_nothing(self) -> None:
        card = _permission_card()
        evidence = {**card.evidence, "about": _about(ANOTHER_ISSUE).to_evidence()}
        DeferredQuestion.objects.filter(pk=card.pk).update(evidence=evidence)
        card.refresh_from_db()

        assert tap_on_slack(card, ALLOW)

        assert OwnerGrant.objects.count() == 0

    def test_a_card_about_an_item_outside_its_ticket_that_shows_no_permission_grants_nothing(self) -> None:
        card = _asked(_card(about=_about()))

        assert tap_on_slack(card, ALLOW)

        refused, _ = _write_a_note(COLLEAGUES_ISSUE)
        assert OwnerGrant.objects.count() == 0
        refused.post_issue_comment.assert_not_called()

    def test_a_card_about_its_own_ticket_still_records_the_wildcard_on_that_ticket(self) -> None:
        card = _asked(_card(about=_about(OWN_TICKET.replace("/-/issues/", "/-/work_items/"))))

        assert tap_on_slack(card, ALLOW)

        grant = OwnerGrant.objects.get()
        assert (grant.gates, grant.subject) == ([ALL_GATES], OWN_TICKET)

    def test_an_escape_answer_creates_no_standing_grant(self) -> None:
        for gate in ("raw_issue_write", "gate_bypass"):
            with self.subTest(gate):
                scope = EscapeScope(
                    gate=gate,
                    reason=f"the note on {COLLEAGUES_ISSUE}",
                    actor="agent",
                    subject="/work/repo",
                    head="abc",
                    action_digest=gate,
                    session_id="s",
                    call_id=gate,
                )
                action = ActionRequest(
                    kind=OwnerActionKind.ESCAPE, target=gate, binding=scope.binding(), scope=asdict(scope)
                )
                card = DeferredQuestion.record(
                    f"Should I allow one exception number {len(gate)}?",
                    dedupe_marker=action_marker(action),
                    card=_card(about=_about(), action=action),
                    composed=True,
                )

                assert tap_on_slack(card, ALLOW)

                assert OwnerGrant.objects.count() == 0

    def test_a_decline_records_no_grant_and_closes_the_card(self) -> None:
        card = _permission_card()

        assert tap_on_slack(card, "Do not post")

        assert OwnerGrant.objects.count() == 0

    def test_a_decline_on_a_card_marking_both_options_recommended_grants_nothing(self) -> None:
        card = _both_recommended(_asked(_card(about=_about(OWN_TICKET))))

        assert tap_on_slack(card, "Do not post")

        assert OwnerGrant.objects.count() == 0

    def test_a_card_marking_both_options_recommended_shows_no_permission(self) -> None:
        assert card_scope(_both_recommended(_permission_card())) is None


class ACardStaysOpenWhenItsGrantWouldNotTakeEffectTest(TestCase):
    def test_a_grant_the_note_writer_would_refuse_leaves_the_card_open_with_one_reason_and_no_grant(self) -> None:
        card = _permission_card(f"{COLLEAGUES_ISSUE}#note_5")

        assert not tap_on_slack(card, ALLOW)
        assert not tap_on_slack(card, ALLOW)

        card.refresh_from_db()
        [audit] = DeferredQuestionAudit.objects.filter(question=card, action="grant_gap")
        assert (card.is_pending, OwnerGrant.objects.count()) == (True, 0)
        assert "raw_issue_write" in audit.note
        assert "\n" not in audit.note

    def test_a_wildcard_grant_that_cannot_be_recorded_never_keeps_a_card_open(self) -> None:
        card = _asked(_card(about=_about(OWN_TICKET)))

        with (
            patch.object(OwnerGrantManager, "record", side_effect=RuntimeError("the store is down")),
            self.assertLogs("teatree.loop.owner_grant_recorder", level="ERROR"),
        ):
            assert tap_on_slack(card, ALLOW)

        card.refresh_from_db()
        assert (card.is_pending, OwnerGrant.objects.count()) == (False, 0)


class AYesOnTheDashboardRecordsTheSameGrantTest(TestCase):
    def test_an_admin_s_yes_in_the_inbox_with_no_chat_records_the_grant_the_note_writer_accepts(self) -> None:
        assert notify.resolve_owner_dm_backend()[0] is None
        card = _permission_card()

        status = signed_in("amy", DashRole.ADMIN).post(reverse("dash:inbox_answer", args=[card.pk]), {"choice": ALLOW})

        grant = OwnerGrant.objects.get()
        assert (status.status_code, grant.gates, grant.subject, grant.quote_found, grant.recorded_by) == (
            302,
            ["raw_issue_write"],
            COLLEAGUES_ISSUE,
            True,
            "gitlab:amy",
        )
        posted, _ = _write_a_note(COLLEAGUES_ISSUE)
        posted.post_issue_comment.assert_called_once()


class AYesThroughAToolSettlesTheCardAndGrantsNothingTest(TestCase):
    def test_an_admin_s_yes_sent_through_the_question_tool_with_their_key_closes_the_card_and_records_no_grant(
        self,
    ) -> None:
        signed_in("amy", DashRole.ADMIN)
        card = _permission_card()

        with (
            acting_as(Caller("gitlab:amy", AskerLevel.ADMIN, CallerKind.PERSON, "test", over_network=True)),
            verified_identity("gitlab:amy"),
        ):
            result = async_to_sync(question_answer)(card.pk, ALLOW)

        card.refresh_from_db()
        trail = list(
            DeferredQuestionAudit.objects.filter(question=card, action="no_grant").values_list("note", flat=True)
        )
        assert (result["ok"], card.is_pending, card.answer_text, OwnerGrant.objects.count()) == (True, False, ALLOW, 0)
        assert trail == ["settled through a tool; no standing permission recorded"]
        refused, _ = _write_a_note(COLLEAGUES_ISSUE)
        refused.post_issue_comment.assert_not_called()


def _recorded_wrong(
    card: DeferredQuestion, *, answer: str = ALLOW, recorded_by: str = "slack-listener:U1"
) -> OwnerGrant:
    DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel="D0OWNER", slack_ts=_CARD_TS)
    card.refresh_from_db()
    card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    return OwnerGrant.objects.record(
        quote=answer,
        source=f"slack:D0OWNER:{_CARD_TS}",
        recorded_by=recorded_by,
        scope=GrantScope(gates=(ALL_GATES,), subject=OWN_TICKET),
        witness=GrantWitness(quote_found=True),
    )


def _scope_of(grant: OwnerGrant) -> tuple[list[str], str]:
    grant.refresh_from_db()
    return grant.gates, grant.subject


class AGrantThatDiffersFromItsCardIsRepairedOnRequestTest(TestCase):
    def test_the_dry_run_lists_the_change_and_writes_nothing(self) -> None:
        wrong = _recorded_wrong(_permission_card())
        out = io.StringIO()

        call_command("grant", "repair", stdout=out)

        assert f"owner grant {wrong.pk}" in out.getvalue()
        assert "1 grant(s) to repair (dry run)" in out.getvalue()
        assert _scope_of(wrong) == ([ALL_GATES], OWN_TICKET)

    def test_applying_re_derives_gate_and_subject_once_and_logs_the_change(self) -> None:
        wrong = _recorded_wrong(_permission_card())

        with self.assertLogs("teatree.core.answering.owner_grant_repair", level="INFO") as logged:
            first = repair_recorded_grants(apply=True)
        second = repair_recorded_grants(apply=True)

        assert (len(first), second, len(logged.output)) == (1, [], 1)
        assert _scope_of(wrong) == (["raw_issue_write"], COLLEAGUES_ISSUE)
        posted, _ = _write_a_note(COLLEAGUES_ISSUE)
        posted.post_issue_comment.assert_called_once()

    def test_an_agent_cannot_apply_a_repair(self) -> None:
        wrong = _recorded_wrong(_permission_card())

        with (
            patch("teatree.core.management.commands.grant.direct_owner_action", return_value=False),
            pytest.raises(SystemExit) as refused,
        ):
            call_command("grant", "repair", apply=True, stderr=io.StringIO())

        assert refused.value.code == 2
        assert _scope_of(wrong) == ([ALL_GATES], OWN_TICKET)

    def test_a_card_that_showed_no_permission_or_was_declined_repairs_nothing(self) -> None:
        _recorded_wrong(_asked(_card(about=_about())))
        assert repair_recorded_grants() == []
        OwnerGrant.objects.all().delete()
        DeferredQuestion.objects.all().delete()
        Ticket.objects.all().delete()

        _recorded_wrong(_permission_card(), answer="Do not post")

        assert repair_recorded_grants() == []

    def test_a_grant_a_person_recorded_in_a_terminal_is_left_alone(self) -> None:
        _recorded_wrong(_permission_card(), recorded_by="cli")

        assert repair_recorded_grants() == []
