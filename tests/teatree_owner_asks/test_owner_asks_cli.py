"""``t3 teatree asks``: the status exit code, read-back evidence, the owner's word and the published snapshot."""

import datetime as dt
import json
import stat
import tempfile
from contextlib import chdir
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConfigSetting, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.ops.models.operator import OperatorRole
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import (
    Actor,
    AskSource,
    AskState,
    EventKind,
    RefKind,
    VersionKind,
    VersionStatus,
)
from teatree.owner_asks import cards, snapshot, stall
from teatree.owner_asks.owner_ask_pointer import SNAPSHOT_SCHEMA, digest, fingerprint_of
from teatree.owner_asks.owner_ask_settings import STALE_AFTER_HOURS
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._owner_ask_kit import (
    AGENT_SLACK_ID,
    ONE_CHANGELOG_REQUEST,
    OWNER_SLACK_ID,
    advance_to,
    answered_card,
    ask_in,
    asks,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    owner_dm,
    owner_proof,
    owner_says,
    register_owner,
    says_and_files,
    status_json,
    summary_of,
)

_FIXTURE_CREDENTIAL = "fixture-read-access"
MERGE_REQUEST = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/9"
PRODUCT_MERGE_REQUEST = "https://gitlab.com/example-group/example-product/-/merge_requests/9"
SUMMARY = "an agent summary of the request"


def scratch(case: TestCase) -> Path:
    return Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()


def long_ago(ask: OwnerAsk, hours: int = 25) -> None:
    OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=hours))


class TestStatusExitsNonZeroWhileSomethingNeedsTheOwnersAttention(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_an_ask_without_evidence_past_the_limit_is_stale_until_fresh_evidence_arrives(self) -> None:
        ask = filed_ask()
        assert asks("status")[0] == 0
        long_ago(ask)

        code, text = asks("status")
        assert (code, "STALE (no evidence for 24h)" in text) == (1, True)

        asks("evidence", str(ask.pk), "--kind", "note", "--ref", "plan", "--observed", "plan written")
        assert asks("status")[0] == 0

    def test_an_unfiled_owner_message_fails_the_status_until_it_has_a_disposition(self) -> None:
        message = owner_says("ok, thanks", key="slack:t3-teatree:1.1")

        code, text = asks("status")
        assert (code, f"UNFILED message:{message.pk}" in text) == (1, True)

        asks("file", str(message.pk), "--not-an-ask", "an acknowledgement")
        assert asks("status")[0] == 0

    def test_the_stale_limit_is_the_registered_setting(self) -> None:
        ask = filed_ask()
        long_ago(ask, hours=2)
        assert asks("status")[0] == 0
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {STALE_AFTER_HOURS: 1}})
        assert asks("status")[0] == 1


class TestFilingGivesEveryOwnerMessageOneDisposition(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_message_files_to_a_new_ask_an_existing_ask_or_a_card(self) -> None:
        first = owner_says(key="k1")
        asks("file", str(first.pk), "--summary", SUMMARY)
        ask = OwnerAsk.objects.get()
        second = owner_says("and keep the history readable", key="k2")
        asks("file", str(second.pk), "--ask", str(ask.pk), "--summary", SUMMARY)
        third = owner_says("yes the second option", key="k3")
        question = answered_card("the second option")
        asks("file", str(third.pk), "--card", str(question.pk))

        third.refresh_from_db()
        assert list(ask.messages.values_list("pk", flat=True)) == [first.pk, second.pk]
        assert (third.disposition, third.deferred_question_id) == (Disposition.CARD_ANSWER, question.pk)
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskMessage.objects.filter(pk=third.pk).update(deferred_question=None)
        assert not OwnerAskMessage.objects.unfiled().exists()

    def test_a_message_that_already_has_a_disposition_is_refused_not_a_traceback(self) -> None:
        message = owner_says(key="k-twice")
        asks("file", str(message.pk), "--summary", SUMMARY)
        question = answered_card("an acknowledgement")

        for args in (
            ("file", str(message.pk)),
            ("file", str(message.pk), "--not-an-ask", "an acknowledgement"),
            ("file", str(message.pk), "--card", str(question.pk)),
        ):
            with self.subTest(args=args), pytest.raises(CommandError, match="already has a disposition"):
                call_command("asks", *args, stdout=StringIO())

        assert OwnerAsk.objects.count() == 1

    def test_a_message_cannot_be_filed_onto_a_closed_ask_and_stays_unfiled_where_status_still_sees_it(self) -> None:
        with core_agrees_on_the_owner():
            closed = {state: ask_in(state) for state in (AskState.ACKNOWLEDGED, AskState.WITHDRAWN)}

        for state, ask in closed.items():
            message = owner_says(f"one more thing after {state}", key=f"k-{state}")
            with self.subTest(state=state), pytest.raises(CommandError, match=rf"ask:{ask.pk} is closed"):
                call_command("asks", "file", str(message.pk), "--ask", str(ask.pk), stdout=StringIO())

            message.refresh_from_db()
            assert message.disposition == Disposition.UNFILED
            assert f"UNFILED message:{message.pk}" in asks("status")[1]

    def test_a_message_cannot_be_filed_as_the_answer_to_a_card_nobody_answered(self) -> None:
        message = owner_says("looks fine to me", key="k-unanswered")
        question = DeferredQuestion.objects.create(question="Narrow the patch?")

        with pytest.raises(CommandError, match=f"question {question.pk} has no answer"):
            call_command("asks", "file", str(message.pk), "--card", str(question.pk), stdout=StringIO())

        message.refresh_from_db()
        assert message.disposition == Disposition.UNFILED

    def test_add_records_an_ask_for_the_owner_files_it_and_links_its_ticket(self) -> None:
        ticket = Ticket.objects.create()
        words = "Keep a log of every deploy and say when each one was finished"
        _, out = asks("add", words, "--summary", SUMMARY, "--ticket", str(ticket.pk))
        ask = OwnerAsk.objects.get()
        assert ask.messages.get().shingle_digests == list(fingerprint_of(words).shingle_digests) != []

        assert out.strip() == f"ask:{ask.pk}"
        assert (ask.source, ask.asker.role, ask.messages.get().disposition, ask.ticket) == (
            AskSource.CLI,
            OperatorRole.ADMIN,
            Disposition.FILED,
            ticket,
        )


class TestNothingIsWrittenOnAClosedAsk(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_closed_ask_takes_no_owner_card_no_evidence_and_no_verification(self) -> None:
        with core_agrees_on_the_owner():
            closed = {state: ask_in(state) for state in (AskState.ACKNOWLEDGED, AskState.WITHDRAWN)}

        for state, ask in closed.items():
            events_before = ask.events.count()
            for args in (
                ("need", str(ask.pk), "which repo?"),
                ("evidence", str(ask.pk), "--kind", "note", "--ref", "x"),
                ("verify", "--ask", str(ask.pk)),
            ):
                with self.subTest(state=state, command=args[0]), pytest.raises(CommandError, match="is closed"):
                    call_command("asks", *args, stdout=StringIO())

            assert ask.events.count() == events_before
            assert not DeferredQuestion.objects.filter(
                dedupe_marker__startswith=f"factory-owner-ask:{ask.pk}:"
            ).exists()

    def test_an_agent_cannot_record_evidence_labelled_as_the_owners_word(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        for kind in ("card", "owner_message", "grant"):
            with self.subTest(kind=kind), pytest.raises(CommandError, match="the owner's word"):
                call_command("asks", "evidence", str(ask.pk), "--kind", kind, "--ref", "m1", stdout=StringIO())

        assert not ask.events.filter(kind=EventKind.EVIDENCE).exists()


class TestARefusedCommandLeavesNothingBehind(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_an_ask_added_for_a_ticket_that_does_not_exist_leaves_no_message_behind(self) -> None:
        with pytest.raises(CommandError, match="no ticket 99999"):
            call_command(
                "asks",
                "add",
                "Keep a log of every deploy",
                "--summary",
                SUMMARY,
                "--ticket",
                "99999",
                stdout=StringIO(),
            )

        assert not OwnerAskMessage.objects.exists()
        assert asks("status")[0] == 0

    def test_a_blank_request_or_proposal_is_refused(self) -> None:
        ask = filed_ask()

        for args in (("add", "  \n ", "--summary", SUMMARY), ("propose", str(ask.pk), " ", "--kind", "narrow")):
            with self.subTest(command=args[0]), pytest.raises(CommandError, match="blank"):
                call_command("asks", *args, stdout=StringIO())

        assert (OwnerAskMessage.objects.count(), ask.versions.count()) == (1, 1)

    def test_a_message_is_given_one_disposition_never_two_at_once(self) -> None:
        message, ask = owner_says(key="k-two"), filed_ask("another thing")

        for args in (("--ask", str(ask.pk), "--not-an-ask", "noise"), ("--card", "1", "--not-an-ask", "noise")):
            with self.subTest(args=args), pytest.raises(CommandError, match="exactly one"):
                call_command("asks", "file", str(message.pk), *args, stdout=StringIO())

        message.refresh_from_db()
        assert message.disposition == Disposition.UNFILED

    def test_a_reason_is_never_blank(self) -> None:
        message = owner_says(key="k-ticket")

        for args, refusal in (
            (("--not-an-ask", " "), "needs a reason"),
            (("--not-an-ask", ""), "needs a reason"),
        ):
            with self.subTest(args=args), pytest.raises(CommandError, match=refusal):
                call_command("asks", "file", str(message.pk), *args, stdout=StringIO())

        message.refresh_from_db()
        assert message.disposition == Disposition.UNFILED

    def test_a_snapshot_that_cannot_be_written_after_the_save_says_the_ask_was_saved(self) -> None:
        with (
            patch.object(snapshot, "publish", side_effect=PermissionError("read-only data dir")),
            pytest.raises(CommandError, match="saved"),
        ):
            call_command("asks", "add", "Keep a log of every deploy", "--summary", SUMMARY, stdout=StringIO())

        assert OwnerAsk.objects.count() == 1


class TestOnlyTheOwnersWordClosesAnAskOrAcceptsAVersion(TestCase):
    def setUp(self) -> None:
        register_owner()

    def ack(self, ask: OwnerAsk, ts: str, *options: str) -> None:
        call_command("asks", "ack", str(ask.pk), "--message", ts, *options, stdout=StringIO())

    def test_the_owners_typed_command_after_the_delivery_acknowledges_the_ask(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        owner_dm("1730000001.000100", text=f"ack ask {ask.pk}")

        with core_agrees_on_the_owner():
            assert asks("ack", str(ask.pk), "--message", "1730000001.000100")[0] == 0

        ask.refresh_from_db()
        assert ask.state == AskState.ACKNOWLEDGED
        assert OwnerAskMessage.objects.get(durable_key=f"slack:{FACTORY_OVERLAY}:1730000001.000100").ask == ask

    def test_a_message_already_filed_elsewhere_cannot_serve_as_the_owners_word(self) -> None:
        ask, other = ask_in(AskState.DELIVERED), filed_ask("something else")
        owner_dm("1730000001.000150", text=f"ack ask {ask.pk}")
        message = OwnerAskMessage.objects.get(durable_key=f"slack:{FACTORY_OVERLAY}:1730000001.000150")
        asks("file", str(message.pk), "--ask", str(other.pk), "--summary", SUMMARY)

        with core_agrees_on_the_owner(), pytest.raises(CommandError, match="already has a disposition"):
            self.ack(ask, "1730000001.000150")

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED

    def test_a_command_message_already_filed_onto_this_ask_still_serves_as_the_owners_word(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        owner_dm("1730000001.000160", text=f"ack ask {ask.pk}")
        message = OwnerAskMessage.objects.get(durable_key=f"slack:{FACTORY_OVERLAY}:1730000001.000160")
        asks("file", str(message.pk), "--ask", str(ask.pk), "--summary", SUMMARY)

        with core_agrees_on_the_owner():
            assert asks("ack", str(ask.pk), "--message", "1730000001.000160")[0] == 0

        ask.refresh_from_db()
        assert ask.state == AskState.ACKNOWLEDGED

    def test_nothing_but_his_own_typed_command_closes_an_ask_and_the_rest_stays_a_request_of_its_own(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        not_commands = (
            "please also make the report weekly",
            f"ask {ask.pk} is wrong, I said ONE page",
            f"ack ask {ask.pk}0",
            f"ack ask {ask.pk}, but make it weekly",
            f"withdraw ask {ask.pk}",
        )
        for number, text in enumerate(not_commands):
            owner_dm(f"1730000001.00080{number}", text=text)

        with core_agrees_on_the_owner():
            for number in range(len(not_commands)):
                with pytest.raises(CommandError, match="not the owner's own command"):
                    self.ack(ask, f"1730000001.00080{number}")

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED
        assert OwnerAskMessage.objects.filter(disposition=Disposition.UNFILED).count() == len(not_commands)

    def test_no_other_word_acknowledges_a_delivery(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        owner_dm("1730000001.000200", user=AGENT_SLACK_ID, text=f"ack ask {ask.pk}")
        owner_dm("1730000001.000300", text=f"ack ask {ask.pk}")
        PendingChatInjection.objects.filter(slack_ts="1730000001.000300").update(
            received_at=ask.events.get(to_state=AskState.DELIVERED).created_at - dt.timedelta(hours=1)
        )

        with core_agrees_on_the_owner():
            for message, reason in (
                ("1730000001.000200", "not from the owner"),
                ("1730000001.000300", "predates"),
                ("1730000001.999999", "no direct message"),
            ):
                with pytest.raises(CommandError, match=reason):
                    self.ack(ask, message)

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED

    def test_an_ask_that_is_not_delivered_is_refused_by_name_not_by_the_database(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        owner_dm("1730000001.000350", text=f"ack ask {ask.pk}")

        with core_agrees_on_the_owner(), pytest.raises(CommandError, match="only a delivered ask is acknowledged"):
            self.ack(ask, "1730000001.000350")

    def test_a_proposal_on_a_closed_ask_is_a_command_error_not_a_traceback(self) -> None:
        with core_agrees_on_the_owner():
            ask = ask_in(AskState.WITHDRAWN)

        with pytest.raises(CommandError):
            asks("propose", str(ask.pk), "after the next release", "--kind", "defer")

    def test_the_owners_typed_accept_puts_that_version_in_force_and_only_that_one(self) -> None:
        ask = filed_ask()
        asks("propose", str(ask.pk), "after the next release", "--kind", "defer")
        owner_dm("1730000001.000400", text=f"accept ask #{ask.pk} v3")
        owner_dm("1730000001.000450", text=f"Accept ask {ask.pk} v2.")

        with core_agrees_on_the_owner():
            with pytest.raises(CommandError, match="not the owner's own command"):
                self.ack(ask, "1730000001.000400", "--accept-version", "2")
            assert asks("ack", str(ask.pk), "--accept-version", "2", "--message", "1730000001.000450")[0] == 0

        assert ask.in_force_version().statement == "after the next release"
        assert ask.versions.get(number=2).status == VersionStatus.IN_FORCE
        assert ask.state == AskState.ASKED

    def test_withdrawing_needs_his_typed_withdraw_and_nobody_elses(self) -> None:
        ask = filed_ask()
        owner_dm("1730000001.000500", user=AGENT_SLACK_ID, text=f"withdraw ask {ask.pk}")
        owner_dm("1730000001.000550", text=f"ack ask {ask.pk}")
        owner_dm("1730000001.000600", text=f"withdraw ask {ask.pk}")

        with core_agrees_on_the_owner():
            for message, reason in (("1730000001.000500", "not from the owner"), ("1730000001.000550", "own command")):
                with pytest.raises(CommandError, match=reason):
                    call_command("asks", "withdraw", str(ask.pk), "--message", message, stdout=StringIO())
            assert asks("withdraw", str(ask.pk), "--message", "1730000001.000600")[0] == 0

        ask.refresh_from_db()
        assert ask.state == AskState.WITHDRAWN


class TestReadingAnAsk(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_list_names_the_open_asks_and_show_gives_one_in_full(self) -> None:
        ask = filed_ask()
        ask.propose_version(VersionKind.NARROW, "order pages only", author=Actor.AGENT)
        advance_to(ask, AskState.PLANNED)
        with core_agrees_on_the_owner():
            withdrawn = ask_in(AskState.WITHDRAWN)

        open_only = asks("list")[1]
        everything = asks("list", "--all")[1]
        shown = asks("show", str(ask.pk))[1]
        document = json.loads(asks("show", str(ask.pk), "--json")[1])

        assert (f"ask:{ask.pk}" in open_only, f"ask:{withdrawn.pk}" in open_only) == (True, False)
        assert f"ask:{withdrawn.pk}" in everything
        assert summary_of(ONE_CHANGELOG_REQUEST) in shown
        assert ONE_CHANGELOG_REQUEST not in shown
        assert "v2 narrow proposed (agent): order pages only" in shown
        assert "transition asked>planned" in shown
        assert [(m["summary"], m["text_sha256"]) for m in document["messages"]] == [
            (summary_of(ONE_CHANGELOG_REQUEST), digest(ONE_CHANGELOG_REQUEST))
        ]

    def test_a_reference_to_something_that_does_not_exist_is_refused_by_name(self) -> None:
        message = owner_says(key="k-ref")
        for args, name in (
            (("show", "999"), "no ask:999"),
            (("file", "999"), "no message:999"),
            (("file", str(message.pk), "--card", "999"), "no question 999"),
            (("add", "Keep a log", "--summary", SUMMARY, "--ticket", "999"), "no ticket 999"),
        ):
            with self.subTest(args=args), pytest.raises(CommandError, match=name):
                call_command("asks", *args, stdout=StringIO())

    def test_show_says_what_status_says_about_a_stale_ask(self) -> None:
        ask = filed_ask()
        long_ago(ask, 30)

        (listed,) = status_json()["asks"]
        document = json.loads(asks("show", str(ask.pk), "--json")[1])

        assert listed["stale"]
        assert (document["stale"], document["idle_hours"]) == (listed["stale"], listed["idle_hours"])

    def test_an_agent_id_carrying_a_credential_is_redacted_wherever_the_ask_is_shown(self) -> None:
        ask = confirmed(filed_ask())
        asks("link", str(ask.pk), "--agent-id", "token=hunter2value")

        for text in (asks("status", "--json")[1], asks("show", str(ask.pk))[1]):
            assert "hunter2value" not in text


class TestEvidenceIsReadBackAndReVerified(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_evidence_without_a_reference_moves_nothing(self) -> None:
        ask = ask_in(AskState.ASKED)

        with pytest.raises(CommandError, match="needs a reference"):
            call_command(
                "asks", "evidence", str(ask.pk), "--kind", "note", "--ref", "", "--to", "planned", stdout=StringIO()
            )

        ask.refresh_from_db()
        assert ask.state == AskState.ASKED

    def test_a_delivered_file_changed_after_the_read_back_makes_the_ask_stale(self) -> None:
        artefact = scratch(self) / "changelog.md"
        artefact.write_text("one changelog\n")
        ask = ask_in(AskState.IN_FLIGHT)

        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact), "--to", "delivered")
        assert asks("verify")[0] == 0
        artefact.write_text("the order pages\n")

        code, out = asks("verify")
        assert (code, f"ask:{ask.pk} STALE {artefact}" in out) == (1, True)
        assert asks("verify")[0] == 1
        assert status_json()["asks"][0]["stale"] == "evidence changed since it was recorded"
        assert ask.events.filter(kind=EventKind.VERIFY_MISMATCH).count() == 1
        assert asks("status")[0] == 1

        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact))
        assert (asks("status")[0], asks("verify")[0]) == (0, 0)

    def test_only_a_fresh_read_back_of_the_same_artefact_clears_a_changed_one(self) -> None:
        artefact = scratch(self) / "changelog.md"
        other = scratch(self) / "other.md"
        artefact.write_text("one changelog\n")
        other.write_text("unrelated\n")
        ask = ask_in(AskState.IN_FLIGHT)
        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact), "--to", "delivered")
        artefact.write_text("the order pages\n")
        asks("verify")

        asks("evidence", str(ask.pk), "--kind", "note", "--ref", "plan", "--observed", "looked at it")
        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(other))

        assert (asks("status")[0], asks("verify")[0]) == (1, 1)
        assert ask.events.filter(kind=EventKind.VERIFY_MISMATCH).count() == 1

    def test_a_loop_re_read_that_clears_a_mismatch_does_not_restart_the_stale_clock(self) -> None:
        artefact = scratch(self) / "changelog.md"
        artefact.write_text("one changelog\n")
        ask = ask_in(AskState.IN_FLIGHT)
        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact), "--to", "delivered")
        artefact.write_text("the order pages\n")
        asks("verify")
        long_ago(ask)
        artefact.write_text("one changelog\n")

        assert asks("verify")[0] == 0

        ask.refresh_from_db()
        assert timezone.now() - ask.last_evidence_at > dt.timedelta(hours=24)
        assert ask.events.filter(kind=EventKind.VERIFY_CLEARED).count() == 1
        assert status_json()["asks"][0]["stale"] == "no evidence for 24h"

    def test_a_relative_reference_is_recorded_as_an_absolute_path_so_verify_reads_the_same_file(self) -> None:
        directory = scratch(self)
        (directory / "changelog.md").write_text("one changelog\n")
        (directory / "module.py").write_text("first\nsecond\n")
        ask = ask_in(AskState.IN_FLIGHT)

        with chdir(directory):
            asks("evidence", str(ask.pk), "--kind", "file", "--ref", "changelog.md")
            asks("evidence", str(ask.pk), "--kind", "snippet", "--ref", "module.py:2")

        recorded = set(ask.events.filter(kind=EventKind.EVIDENCE).values_list("ref", flat=True))
        assert recorded == {str((directory / "changelog.md").resolve()), f"{(directory / 'module.py').resolve()}:2"}
        assert asks("verify")[0] == 0

    def test_a_snippet_is_read_back_by_the_text_of_its_line(self) -> None:
        source = scratch(self) / "module.py"
        source.write_text("first\nsecond\n")
        ask = ask_in(AskState.IN_FLIGHT)
        asks("evidence", str(ask.pk), "--kind", "snippet", "--ref", f"{source}:2", "--to", "delivered")

        source.write_text("changed\nsecond\n")
        assert asks("verify")[0] == 0
        source.write_text("first\nchanged\n")
        assert asks("verify")[0] == 1

    def test_a_snippet_line_before_the_first_is_no_reference_and_gives_no_evidence(self) -> None:
        source = scratch(self) / "module.py"
        source.write_text("first\nsecond\n")
        ask = ask_in(AskState.IN_FLIGHT)

        for line in ("0", "-1"):
            with self.subTest(line=line), pytest.raises(CommandError, match="no evidence without a read-back"):
                call_command(
                    "asks",
                    "evidence",
                    str(ask.pk),
                    "--kind",
                    "snippet",
                    "--ref",
                    f"{source}:{line}",
                    "--to",
                    "delivered",
                )

        ask.refresh_from_db()
        assert (ask.state, ask.events.filter(kind=EventKind.EVIDENCE).count()) == (AskState.IN_FLIGHT, 0)

    def test_a_merge_request_is_read_back_by_its_state_and_head(self) -> None:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        token = ForgeTokenResolution(
            credential="gitlab_token",
            overlay_name=FACTORY_OVERLAY,
            state=ForgeTokenState.TOKEN,
            token=_FIXTURE_CREDENTIAL,
        )
        answers = iter([{"state": "merged", "sha": "a" * 40}, {"state": "merged", "sha": "b" * 40}])
        with (
            patch("teatree.owner_asks.verify.resolve_url_token", return_value=token),
            patch("teatree.owner_asks.verify.read_merge_request", side_effect=lambda *_, **__: next(answers)),
            patch("teatree.owner_asks.conditions.resolve_url_token", return_value=token),
            patch("teatree.owner_asks.conditions.read_merge_request", return_value={"state": "merged"}),
        ):
            asks("evidence", str(ask.pk), "--kind", "forge_mr", "--ref", PRODUCT_MERGE_REQUEST, "--to", "delivered")
            code, out = asks("verify")

        assert (code, "was merged@aaaaaaaaaaaa; now merged@bbbbbbbbbbbb" in out) == (1, True)

    def test_a_merge_request_answer_without_its_state_or_head_gives_no_evidence(self) -> None:
        ask = confirmed(ask_in(AskState.IN_FLIGHT))
        token = ForgeTokenResolution(
            credential="gitlab_token",
            overlay_name=FACTORY_OVERLAY,
            state=ForgeTokenState.TOKEN,
            token=_FIXTURE_CREDENTIAL,
        )
        for answer in ({}, {"state": "merged"}, {"sha": "a" * 40}):
            with (
                patch("teatree.owner_asks.verify.resolve_url_token", return_value=token),
                patch("teatree.owner_asks.verify.read_merge_request", return_value=answer),
                patch("teatree.owner_asks.conditions.resolve_url_token", return_value=token),
                patch("teatree.owner_asks.conditions.read_merge_request", return_value={"state": "merged"}),
                pytest.raises(CommandError, match="no evidence without a read-back"),
            ):
                call_command(
                    "asks",
                    "evidence",
                    str(ask.pk),
                    "--kind",
                    "forge_mr",
                    "--ref",
                    PRODUCT_MERGE_REQUEST,
                    "--to",
                    "delivered",
                )

        ask.refresh_from_db()
        assert (ask.state, ask.events.filter(ref=PRODUCT_MERGE_REQUEST).exists()) == (AskState.IN_FLIGHT, False)

    def test_an_artefact_that_cannot_be_read_gives_no_evidence_and_leaves_the_state_alone(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        with pytest.raises(CommandError, match="no evidence without a read-back"):
            call_command(
                "asks", "evidence", str(ask.pk), "--kind", "file", "--ref", "/nonexistent/x", "--to", "delivered"
            )
        with pytest.raises(CommandError, match="refused"):
            call_command("asks", "evidence", str(ask.pk), "--kind", "note", "--ref", "done", "--to", "delivered")
        ask.refresh_from_db()
        assert ask.state == AskState.IN_FLIGHT

    def test_evidence_cannot_close_an_ask_and_the_refusal_names_the_owners_word(self) -> None:
        ask = ask_in(AskState.DELIVERED)

        with pytest.raises(CommandError, match=r"refused: ask:\d+ is closed only with the owner's proof"):
            call_command("asks", "evidence", str(ask.pk), "--kind", "note", "--ref", "m1", "--to", "acknowledged")
        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED

    def test_an_unreadable_reference_is_reported_not_flagged(self) -> None:
        artefact = scratch(self) / "gone.md"
        artefact.write_text("x")
        ask = ask_in(AskState.IN_FLIGHT)
        asks("evidence", str(ask.pk), "--kind", "file", "--ref", str(artefact), "--to", "delivered")
        artefact.unlink()

        code, out = asks("verify", "--ask", str(ask.pk))

        assert (code, "UNREADABLE" in out) == (1, True)
        assert not ask.events.filter(kind=EventKind.VERIFY_MISMATCH).exists()


class TestTheSnapshotHooksRead(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_status_publishes_the_open_asks_private_and_without_credentials(self) -> None:
        secret = "glpat" + "-abcdefghij1234567890"
        ask = says_and_files(summary=f"Use token {secret} {'x' * 200}")

        asks("status")

        published = snapshot.path()
        document = json.loads(published.read_text())
        text = document["asks"][0]["versions"][0]["summary"]
        assert (document["asks"][0]["id"], secret in text, len(text) <= 280) == (ask.pk, False, True)
        assert stat.S_IMODE(published.stat().st_mode) == 0o600
        assert document["written_at"] > 0
        assert document["schema"] == SNAPSHOT_SCHEMA
        assert OWNER_SLACK_ID not in published.read_text()


class TestRepeatedAsks(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_repeat_is_unattended_and_visible_on_every_store_surface(self) -> None:
        ask = filed_ask("Finish the synthetic coordinator")
        assert ask.times_asked == 1
        assert not OwnerAsk.objects.repeated().exists()
        says_and_files("Finish the synthetic coordinator again", ask=ask)
        assert ask.times_asked == 2
        assert list(OwnerAsk.objects.unattended()) == [ask]
        code, text = asks("status")
        assert code == 1
        assert "x2" in text
        assert "UNATTENDED (" in text
        assert "x2" in asks("list")[1]
        assert "UNATTENDED" in asks("list")[1]
        assert "times asked: 2" in asks("show", str(ask.pk))[1]
        assert "UNATTENDED (" in asks("show", str(ask.pk))[1]
        document = status_json()["asks"][0]
        assert document["times_asked"] == 2
        assert document["unattended"]
        assert json.loads(snapshot.path().read_text())["asks"][0]["times_asked"] == 2
        advance_to(ask, AskState.IN_FLIGHT)
        assert not OwnerAsk.objects.unattended().exists()
        assert asks("status")[0] == 0

    def test_a_planned_repeat_is_unattended_but_closed_and_delivered_asks_never_are(self) -> None:
        ask = filed_ask()
        says_and_files(ask=ask)
        advance_to(ask, AskState.PLANNED)
        assert list(OwnerAsk.objects.unattended()) == [ask]
        ask.advance(AskState.IN_FLIGHT, Evidence(RefKind.NOTE, "start"), actor=Actor.AGENT)
        ask.advance(AskState.DELIVERED, Evidence(RefKind.FILE, "/tmp/synthetic", "read back"), actor=Actor.AGENT)
        assert not OwnerAsk.objects.unattended().exists()
        with core_agrees_on_the_owner():
            ask.acknowledge(owner_proof())
        assert not OwnerAsk.objects.unattended().exists()
        assert json.loads(asks("show", str(ask.pk), "--json")[1])["unattended"] == ""

    def test_the_owners_own_wait_command_is_no_repeat_of_the_ask(self) -> None:
        ask = filed_ask()
        until = (timezone.now() + dt.timedelta(days=5)).date().isoformat()
        owner_dm("1730000950.000100", text=f"wait ask {ask.pk} until {until}")

        with core_agrees_on_the_owner():
            code, _ = asks("wait", str(ask.pk), "--until", until, "--message", "1730000950.000100")

        assert code == 0
        assert OwnerAsk.objects.with_times_asked().get(pk=ask.pk).times_asked == 1
        assert not OwnerAsk.objects.unattended().exists()
        assert asks("status")[0] == 0

    def test_a_command_message_filed_by_hand_before_the_command_runs_is_still_no_repeat(self) -> None:
        ask = filed_ask()
        until = (timezone.now() + dt.timedelta(days=5)).date().isoformat()
        row = owner_dm("1730000960.000100", text=f"wait ask {ask.pk} until {until}")
        message = OwnerAskMessage.objects.capture_pending_chat(row)
        assert message is not None
        asks("file", str(message.pk), "--ask", str(ask.pk), "--summary", SUMMARY)

        with core_agrees_on_the_owner():
            code, _ = asks("wait", str(ask.pk), "--until", until, "--message", "1730000960.000100")

        assert code == 0
        assert OwnerAsk.objects.with_times_asked().get(pk=ask.pk).times_asked == 1
        assert not OwnerAsk.objects.unattended().exists()

    def test_an_ask_an_agent_linked_itself_to_is_not_unattended(self) -> None:
        ask = confirmed(filed_ask())
        says_and_files(ask=ask)
        assert list(OwnerAsk.objects.unattended()) == [ask]

        asks("link", str(ask.pk), "--agent-id", "synthetic-agent")

        assert not OwnerAsk.objects.unattended().exists()

    def test_a_repeated_ask_the_owner_told_us_to_wait_for_or_that_waits_on_his_answer_is_not_unattended(self) -> None:
        waiting, questioned = filed_ask(), filed_ask("Report weekly.")
        for ask in (waiting, questioned):
            says_and_files(ask=ask)
        OwnerAsk.objects.filter(pk=waiting.pk).update(wait_until=timezone.now() + dt.timedelta(days=3))
        cards.ask_for_input(questioned, "Which customer should the patch cover?")

        assert stall.unattended() == []
        assert asks("status")[0] == 0

    def test_only_filed_messages_count_and_withdrawn_repeats_are_closed(self) -> None:
        ask = filed_ask()
        second = owner_says()
        second.mark_not_an_ask("synthetic non-request")
        OwnerAskMessage.objects.filter(pk=second.pk).update(ask=ask)
        assert ask.times_asked == 1
        assert OwnerAsk.objects.with_times_asked().get(pk=ask.pk).times_asked == 1
        says_and_files(ask=ask)
        with core_agrees_on_the_owner():
            ask.withdraw(owner_proof())
        assert not OwnerAsk.objects.unattended().exists()
