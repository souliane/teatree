"""The owner-ask store: forward-only states, a digest and pointer, not text, acknowledged versions, Slack capture."""

import datetime as dt
import itertools
import json
import tempfile
from contextlib import suppress
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import DataError, IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.core.publishing.owner_words import owner_words_verdict
from teatree.hooks import verbatim_paste
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, OwnerAskEvent, OwnerAskVersion
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import (
    EDGES,
    Actor,
    AskOrigin,
    AskSource,
    AskState,
    EventKind,
    RefKind,
    VersionKind,
    VersionStatus,
)
from teatree.ops.models.owner_proof import NotOwnerProofError
from teatree.owner_asks import snapshot
from teatree.owner_asks.owner_ask_pointer import SUMMARY_CHARACTERS, digest
from tests._owner_ask_kit import (
    AGENT_SLACK_ID,
    ONE_CHANGELOG_REQUEST,
    OWNER_SLACK_ID,
    OwnerWithTheLoopOnTestCase,
    answered_card,
    ask_in,
    asks,
    core_agrees_on_the_owner,
    filed_ask,
    owner_dm,
    owner_proof,
    owner_says,
    raised_obligation,
    register_owner,
    summary_of,
    tick,
)

NARROWER = "A changelog for the order pages only, after the next release."
SUMMARY = "an agent summary of the request"


def _transition_event(ask: OwnerAsk, source: str, target: str) -> OwnerAskEvent:
    closes = target in {AskState.ACKNOWLEDGED, AskState.WITHDRAWN}
    return OwnerAskEvent.objects.create(
        ask=ask,
        kind=EventKind.TRANSITION,
        from_state=source,
        to_state=target,
        ref_kind=RefKind.CARD if closes else RefKind.FILE,
        ref="r",
        observed="o",
        actor=Actor.OWNER,
    )


def _break_the_transaction(**_: object) -> None:
    owner = Operator.objects.admins().get()
    for _attempt in range(2):
        OwnerAskMessage.objects.create(
            text_sha256=digest("x"), source=AskSource.CLI, durable_key="duplicate", asker=owner
        )


def asks_call(*args: str) -> None:
    call_command("asks", *args, stdout=StringIO())


def _status_json() -> dict:
    out = StringIO()
    with suppress(SystemExit):
        call_command("asks", "status", "--json", stdout=out)
    return json.loads(out.getvalue())


class TestAnAgentCannotChangeWhatTheOwnerAsked(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_narrower_restatement_stays_proposed_beside_the_original_until_the_owner_accepts_it(self) -> None:
        ask = filed_ask()
        asks_call("propose", str(ask.pk), NARROWER, "--kind", "narrow")
        proposal = ask.versions.get(number=2)

        shown = _status_json()["asks"][0]["versions"]
        assert [(v["status"], v["summary"]) for v in shown] == [
            (VersionStatus.IN_FORCE, summary_of(ONE_CHANGELOG_REQUEST)),
            (VersionStatus.PROPOSED, NARROWER),
        ]

        before_the_proposal = owner_proof(at=proposal.created_at - dt.timedelta(hours=1))
        with core_agrees_on_the_owner():
            for proof in (owner_proof(slack_id=AGENT_SLACK_ID), before_the_proposal):
                with pytest.raises(NotOwnerProofError):
                    proposal.accept(proof)
        assert ask.in_force_version().summary == summary_of(ONE_CHANGELOG_REQUEST)

        with core_agrees_on_the_owner():
            proposal.accept(owner_proof("U0OWNER-reply"))
        assert ask.in_force_version().statement == NARROWER
        assert ask.versions.get(number=1).status == VersionStatus.SUPERSEDED

        deferred = ask_in(AskState.IN_FLIGHT)
        asks_call("propose", str(deferred.pk), "Defer it until after the next release.", "--kind", "defer")
        deferral = deferred.versions.get(number=2)
        deferred.refresh_from_db()
        assert (deferred.state, deferred.in_force_version().number, deferral.kind, deferral.status) == (
            AskState.IN_FLIGHT,
            1,
            VersionKind.DEFER,
            VersionStatus.PROPOSED,
        )
        with core_agrees_on_the_owner(), pytest.raises(NotOwnerProofError):
            deferral.accept(owner_proof(slack_id=AGENT_SLACK_ID))

    def test_a_proposal_is_no_progress_so_it_does_not_restart_the_stale_clock(self) -> None:
        ask = filed_ask()
        long_ago = timezone.now() - dt.timedelta(hours=30)
        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=long_ago)

        asks_call("propose", str(ask.pk), NARROWER, "--kind", "defer")

        ask.refresh_from_db()
        assert ask.last_evidence_at == long_ago

    def test_a_raw_write_cannot_put_an_agent_version_in_force_without_an_acceptance(self) -> None:
        ask = filed_ask()
        proposal = ask.propose_version(VersionKind.DEFER, "after the bump", author=Actor.AGENT)
        OwnerAskVersion.objects.filter(pk=ask.versions.get(number=1).pk).update(status=VersionStatus.SUPERSEDED)

        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=proposal.pk).update(status=VersionStatus.IN_FORCE)

    def test_a_forged_acceptance_still_cannot_put_two_versions_in_force_or_share_a_number(self) -> None:
        ask = filed_ask()
        proposal = ask.propose_version(VersionKind.DEFER, "after the bump", author=Actor.AGENT)

        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=proposal.pk).update(status=VersionStatus.IN_FORCE, accepted_proof_ref="x")
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.create(
                ask=ask,
                number=proposal.number,
                text="y",
                kind=VersionKind.REWORD,
                status=VersionStatus.PROPOSED,
                author=Actor.AGENT,
            )

    def test_a_delivered_ask_is_acknowledged_only_by_the_owner_after_the_delivery(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        delivered_at = ask.events.get(to_state=AskState.DELIVERED).created_at

        with core_agrees_on_the_owner():
            for proof in (
                owner_proof(slack_id=AGENT_SLACK_ID),
                owner_proof(at=delivered_at - dt.timedelta(hours=1)),
            ):
                with pytest.raises(NotOwnerProofError):
                    ask.acknowledge(proof)
            assert ask.state == AskState.DELIVERED

            ask.acknowledge(owner_proof("U0OWNER-yes"))

        assert ask.state == AskState.ACKNOWLEDGED

    def test_nothing_is_proposed_or_accepted_on_an_ask_that_is_closed(self) -> None:
        open_ask = filed_ask()
        proposal = open_ask.propose_version(VersionKind.DEFER, "after the bump", author=Actor.AGENT)
        with core_agrees_on_the_owner():
            open_ask.withdraw(owner_proof())
            closed = ask_in(AskState.ACKNOWLEDGED)

        for ask in (open_ask, closed):
            with pytest.raises(OwnerAskError, match="is closed"):
                ask.propose_version(VersionKind.NARROW, NARROWER, author=Actor.AGENT)
        with core_agrees_on_the_owner(), pytest.raises(OwnerAskError, match="is closed"):
            proposal.accept(owner_proof())
        assert open_ask.versions.count() == 2
        assert open_ask.in_force_version().summary == summary_of(ONE_CHANGELOG_REQUEST)

    def test_a_proposal_taken_by_another_process_cannot_be_accepted_again_from_a_stale_copy(self) -> None:
        ask = filed_ask()
        proposal = ask.propose_version(VersionKind.DEFER, "after the bump", author=Actor.AGENT)
        stale_copy = OwnerAskVersion.objects.get(pk=proposal.pk)
        with core_agrees_on_the_owner():
            proposal.accept(owner_proof("U0OWNER-reply"))
            with pytest.raises(OwnerAskError, match="not proposed"):
                stale_copy.accept(owner_proof("U0OWNER-reply-2"))
        assert ask.versions.filter(status=VersionStatus.IN_FORCE).count() == 1
        assert ask.events.filter(kind=EventKind.VERSION_ACCEPTED).count() == 1

    def test_an_owner_word_older_than_the_ask_cannot_withdraw_it(self) -> None:
        ask = filed_ask()

        with core_agrees_on_the_owner():
            with pytest.raises(NotOwnerProofError, match="predates"):
                ask.withdraw(owner_proof(at=ask.created_at - dt.timedelta(hours=1)))
            assert ask.state == AskState.ASKED
            ask.withdraw(owner_proof("U0OWNER-drop-it"))

        assert ask.state == AskState.WITHDRAWN

    def test_the_owner_proof_must_be_the_active_owner_and_agree_with_core(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        with pytest.raises(NotOwnerProofError):
            ask.acknowledge(owner_proof())
        with (
            patch("teatree.ops.models.owner_proof.resolve_user_id", return_value="U0SOMEONE"),
            pytest.raises(NotOwnerProofError),
        ):
            ask.withdraw(owner_proof())
        assert ask.state == AskState.DELIVERED


class TestStatesOnlyMoveForwardWithEvidence(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_raw_state_update_off_the_edge_list_raises_for_every_pair(self) -> None:
        for source, target in itertools.permutations(AskState, 2):
            if (source, target) in EDGES:
                continue
            with self.subTest(source=source, target=target):
                with core_agrees_on_the_owner():
                    ask = ask_in(source)
                with pytest.raises(IntegrityError), transaction.atomic():
                    OwnerAsk.objects.filter(pk=ask.pk).update(state=target)
                with pytest.raises(IntegrityError), transaction.atomic():
                    _transition_event(ask, source, target)

    def test_an_allowed_edge_moves_only_when_its_event_row_exists(self) -> None:
        for source, target in EDGES:
            with self.subTest(source=source, target=target):
                with core_agrees_on_the_owner():
                    ask = ask_in(source)
                with pytest.raises(IntegrityError), transaction.atomic():
                    OwnerAsk.objects.filter(pk=ask.pk).update(state=target)
                _transition_event(ask, source, target)
                assert OwnerAsk.objects.filter(pk=ask.pk).update(state=target) == 1

    def test_a_copy_read_before_another_process_moved_the_row_cannot_move_it_again(self) -> None:
        ask = ask_in(AskState.ASKED)
        stale = OwnerAsk.objects.get(pk=ask.pk)
        ask.advance(AskState.PLANNED, Evidence(RefKind.NOTE, "plan"), actor=Actor.AGENT)

        with pytest.raises(OwnerAskError, match="another process moved it"):
            stale.advance(AskState.PLANNED, Evidence(RefKind.NOTE, "plan again"), actor=Actor.AGENT)

        assert ask.events.filter(kind=EventKind.TRANSITION, to_state=AskState.PLANNED).count() == 1

    def test_an_ask_is_born_asked(self) -> None:
        ask = filed_ask()
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAsk.objects.create(asker=ask.asker, source=ask.source, state=AskState.DELIVERED)

    def test_delivered_needs_a_read_back_of_the_artefact(self) -> None:
        ask = filed_ask()
        ask.advance(AskState.PLANNED, Evidence(RefKind.NOTE, "plan"), actor=Actor.AGENT)
        ask.advance(AskState.IN_FLIGHT, Evidence(RefKind.TASK, "task:1"), actor=Actor.LOOP)
        artifact = Path(self.enterContext(tempfile.TemporaryDirectory())) / "artifact.txt"
        artifact.write_text("delivered artifact")

        # A bare forge number cannot supply the required merge/deploy read-back.
        with pytest.raises(OwnerAskError, match="is not delivered"):
            ask.advance(AskState.DELIVERED, Evidence(RefKind.FORGE_MR, "!7", "merged@abc"), actor=Actor.AGENT)
        with pytest.raises(IntegrityError), transaction.atomic():
            ask.advance(AskState.DELIVERED, Evidence(RefKind.FILE, str(artifact), ""), actor=Actor.AGENT)
        with pytest.raises(IntegrityError), transaction.atomic():
            ask.advance(AskState.DELIVERED, Evidence(RefKind.NOTE, "done", "yes"), actor=Actor.AGENT)

        observed = f"sha256:{digest(artifact.read_text())}"
        ask.advance(AskState.DELIVERED, Evidence(RefKind.FILE, str(artifact), observed), actor=Actor.AGENT)
        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED

    def test_the_database_refuses_a_closing_event_that_is_not_the_owners_word(self) -> None:
        ask = ask_in(AskState.ASKED)
        for actor, ref_kind in ((Actor.AGENT, RefKind.OWNER_MESSAGE), (Actor.OWNER, RefKind.NOTE)):
            with self.subTest(actor=actor, ref_kind=ref_kind), pytest.raises(IntegrityError), transaction.atomic():
                OwnerAskEvent.objects.create(
                    ask=ask,
                    kind=EventKind.TRANSITION,
                    from_state=AskState.ASKED,
                    to_state=AskState.WITHDRAWN,
                    ref_kind=ref_kind,
                    ref="m",
                    actor=actor,
                )
        with core_agrees_on_the_owner():
            ask.withdraw(owner_proof())
        assert ask.state == AskState.WITHDRAWN

    def test_advance_cannot_close_an_ask_even_under_the_owners_name(self) -> None:
        asked, delivered = ask_in(AskState.ASKED), ask_in(AskState.DELIVERED)

        for ask, closing in ((asked, AskState.WITHDRAWN), (delivered, AskState.ACKNOWLEDGED)):
            with (
                self.subTest(closing=closing),
                pytest.raises(OwnerAskError, match="closed only with the owner's proof"),
            ):
                ask.advance(closing, Evidence(RefKind.OWNER_MESSAGE, "forged"), actor=Actor.OWNER)
            ask.refresh_from_db()

        assert (asked.state, delivered.state) == (AskState.ASKED, AskState.DELIVERED)
        assert not OwnerAskEvent.objects.filter(kind=EventKind.TRANSITION, ref="forged").exists()


class TestAnEventIsNeverRewritten(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_raw_update_of_a_recorded_event_raises(self) -> None:
        event = ask_in(AskState.IN_FLIGHT).events.first()

        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskEvent.objects.filter(pk=event.pk).update(observed="rewritten")
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskEvent.objects.filter(pk=event.pk).update(to_state=AskState.DELIVERED)


class TestTheOwnersWordsAreNotInTheStoreAndTheirDigestIsFixed(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_raw_update_of_a_digest_or_of_a_versions_words_raises(self) -> None:
        ask = filed_ask()
        message = ask.messages.get()
        version = ask.in_force_version()

        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskMessage.objects.filter(pk=message.pk).update(text_sha256=digest(NARROWER))
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=version.pk).update(text_sha256=digest(NARROWER))
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=version.pk).update(text=NARROWER)

    def test_the_database_refuses_owner_words_in_a_version_and_a_summary_that_is_a_copy(self) -> None:
        ask = filed_ask()
        proposal = ask.propose_version(VersionKind.DEFER, "after the bump", author=Actor.AGENT)
        too_long = "x" * (SUMMARY_CHARACTERS + 1)

        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=proposal.pk).update(author=Actor.OWNER)
        with pytest.raises(DataError), transaction.atomic():
            OwnerAskMessage.objects.filter(pk=ask.messages.get().pk).update(summary=too_long)
        with pytest.raises(DataError), transaction.atomic():
            OwnerAskVersion.objects.filter(pk=proposal.pk).update(summary=too_long)

    def test_saving_an_unchanged_row_still_works(self) -> None:
        message = owner_says()
        message.disposition_reason = "noted"
        message.save()
        message.refresh_from_db()
        assert message.text_sha256 == digest(ONE_CHANGELOG_REQUEST)

    def test_a_summary_that_is_the_message_itself_or_too_long_is_refused_and_the_message_stays_unfiled(self) -> None:
        message = owner_says()

        for summary, why in (
            (ONE_CHANGELOG_REQUEST.upper(), "word for word"),
            ("x" * (SUMMARY_CHARACTERS + 1), "at most 240"),
            ("  ", "has no summary"),
        ):
            with self.subTest(why=why), pytest.raises(OwnerAskError, match=why):
                message.file(summary=summary)

        assert OwnerAskMessage.objects.unfiled().count() == 1
        assert not OwnerAsk.objects.exists()

    def test_a_summary_is_scrubbed_of_credentials_before_it_is_kept(self) -> None:
        ask = owner_says().file(summary="retry the upload with glpat-abc123def456 once the next release is out")

        assert "glpat-abc123def456" not in ask.in_force_version().summary
        assert "glpat-abc123def456" not in ask.messages.get().summary


class TestCaptureIsIdempotentAndDisposed(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_message_is_captured_once_per_durable_key_and_starts_unfiled(self) -> None:
        first = owner_says(key="mac:abc")
        again = owner_says("changed on the second capture", key="mac:abc")

        assert again.pk == first.pk
        assert again.text_sha256 == digest(ONE_CHANGELOG_REQUEST)
        assert OwnerAskMessage.objects.unfiled().count() == 1

    def test_a_message_is_disposed_once_and_the_database_holds_each_disposition_to_its_evidence(self) -> None:
        filed = owner_says(key="k1")
        filed.file(summary=SUMMARY)
        dismissed = owner_says("ok thanks", key="k2")
        dismissed.mark_not_an_ask("an acknowledgement, no work")

        assert OwnerAskMessage.objects.unfiled().count() == 0
        assert dismissed.disposition == Disposition.NOT_AN_ASK
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskMessage.objects.filter(pk=dismissed.pk).update(disposition_reason="")
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskMessage.objects.filter(pk=filed.pk).update(ask=None)

    def test_a_message_that_has_a_disposition_cannot_be_disposed_again(self) -> None:
        filed = owner_says(key="k1")
        ask = filed.file(summary=SUMMARY)
        other = owner_says("another", key="k2").file(summary=SUMMARY)
        question = answered_card()

        for dispose in (
            lambda: filed.file(ask=other),
            lambda: filed.file(summary=SUMMARY),
            lambda: filed.mark_not_an_ask("no ask"),
            lambda: filed.mark_card_answer(question),
        ):
            with pytest.raises(OwnerAskError, match="already has a disposition"):
                dispose()

        filed.refresh_from_db()
        assert (filed.disposition, filed.ask_id, OwnerAsk.objects.count()) == (Disposition.FILED, ask.pk, 2)

    def test_an_ask_closed_after_it_was_read_still_refuses_the_message(self) -> None:
        stale = filed_ask()
        with core_agrees_on_the_owner():
            OwnerAsk.objects.get(pk=stale.pk).withdraw(owner_proof())
        late = owner_says("one more thing", key="k-late")

        with pytest.raises(OwnerAskError, match=f"ask:{stale.pk} is closed"):
            late.file(ask=stale)

        late.refresh_from_db()
        assert (stale.state, late.disposition) == (AskState.ASKED, Disposition.UNFILED)

    def test_a_card_that_a_message_answers_cannot_be_deleted_out_from_under_it(self) -> None:
        message = owner_says("yes the second option")
        question = answered_card("the second option")
        message.mark_card_answer(question)

        with pytest.raises(ProtectedError):
            question.delete()

        message.refresh_from_db()
        assert (message.disposition, message.deferred_question_id) == (Disposition.CARD_ANSWER, question.pk)


class TestSlackDirectMessagesAreCaptured(TestCase):
    def setUp(self) -> None:
        register_owner()

    def _dm(
        self, ts: str, text: str = ONE_CHANGELOG_REQUEST, user: str = OWNER_SLACK_ID
    ) -> PendingChatInjection | None:
        return PendingChatInjection.record(
            channel="D0OWNER",
            slack_ts=ts,
            text=text,
            overlay="t3-teatree",
            context=DmContext(user_id=user),
        )

    def test_recording_an_injection_row_stores_one_digest_and_a_pointer_and_no_text(self) -> None:
        text = "  Two things:\n1. one changelog\n2. no release first  "
        row = self._dm("1730000000.000100", text)

        message = OwnerAskMessage.objects.get()
        assert (message.text_sha256, message.source_ref, message.summary, message.pending_chat_injection_id) == (
            digest(text),
            "slack:t3-teatree:1730000000.000100",
            "",
            row.pk,
        )
        assert message.asker.slack_id == OWNER_SLACK_ID
        assert message.disposition == Disposition.UNFILED
        assert message.captured_at == row.received_at

    def test_a_failure_in_the_overlay_write_never_loses_the_injection_row_and_backfill_recovers_it(self) -> None:
        with patch.object(OwnerAskMessage.objects.__class__, "capture", side_effect=_break_the_transaction):
            row = self._dm("1730000000.000200")

        assert PendingChatInjection.objects.filter(pk=row.pk).exists()
        assert not OwnerAskMessage.objects.exists()

        assert [m["source_ref"] for m in _status_json()["unfiled"]] == ["slack:t3-teatree:1730000000.000200"]
        assert OwnerAskMessage.objects.get().pending_chat_injection_id == row.pk
        assert [m["id"] for m in _status_json()["unfiled"]] == [OwnerAskMessage.objects.get().pk]

    def test_backfill_leaves_alone_what_arrived_before_the_store_existed(self) -> None:
        with patch.object(OwnerAskMessage.objects.__class__, "capture", side_effect=RuntimeError("store down")):
            row = self._dm("1730000000.000250")
        PendingChatInjection.objects.filter(pk=row.pk).update(received_at=timezone.now() - dt.timedelta(days=400))

        assert _status_json()["unfiled"] == []
        assert not OwnerAskMessage.objects.exists()

    def test_a_sender_who_is_not_a_registered_operator_is_not_captured(self) -> None:
        self._dm("1730000000.000300", user="U0STRANGER")
        assert not OwnerAskMessage.objects.exists()
        assert _status_json()["unfiled"] == []
        assert not OwnerAskMessage.objects.exists()

    def test_a_registered_colleagues_direct_message_is_not_an_owner_ask(self) -> None:
        Operator.objects.create(gitlab_handle="colleague", slack_id="U0COLLEAGUE", role="collaborator", active=True)

        self._dm("1730000000.000310", user="U0COLLEAGUE")

        assert not OwnerAskMessage.objects.exists()
        assert _status_json()["unfiled"] == []
        assert not OwnerAskMessage.objects.exists()


class TestAnObligationNobodyAskedInTheOwnersName(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_scanner_raising_one_obligation_twice_files_one_row_that_is_not_in_the_owners_words(self) -> None:
        first = raised_obligation("Rebase the stale review branch.", key="scanner:stale-branch:42")
        again = raised_obligation("Rebase the stale review branch.", key="scanner:stale-branch:42")

        assert again.pk == first.pk
        assert OwnerAsk.objects.filter(origin_key="scanner:stale-branch:42").count() == 1
        assert (first.origin, first.asker, first.requester, first.source) == (
            AskOrigin.SCANNER,
            None,
            "scanner-bot",
            AskSource.OBLIGATION,
        )
        original = first.versions.get()
        assert (original.kind, original.status, original.text, original.text_sha256) == (
            VersionKind.ORIGINAL,
            VersionStatus.IN_FORCE,
            "Rebase the stale review branch.",
            digest("Rebase the stale review branch."),
        )
        assert original.author != Actor.OWNER

    def test_a_peer_writes_its_original_as_an_agent_and_a_duty_as_the_loop(self) -> None:
        peer, duty = raised_obligation(origin=AskOrigin.PEER), raised_obligation(origin=AskOrigin.DUTY)

        assert (peer.in_force_version().author, duty.in_force_version().author) == (Actor.AGENT, Actor.LOOP)

    def test_nothing_raises_an_obligation_under_the_owners_origin_or_without_a_key(self) -> None:
        with pytest.raises(OwnerAskError, match="only a peer, a scanner or a duty"):
            raised_obligation(origin=AskOrigin.OWNER)
        with pytest.raises(OwnerAskError, match="durable key"):
            raised_obligation(key=" ")
        assert not OwnerAsk.objects.exists()

    def test_the_database_keeps_the_asker_on_owner_asks_and_off_every_other_origin(self) -> None:
        owner = Operator.objects.admins().get()
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAsk.objects.create(origin=AskOrigin.OWNER, asker=None, source=AskSource.CLI)
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAsk.objects.create(origin=AskOrigin.SCANNER, asker=owner, source=AskSource.OBLIGATION)
        OwnerAsk.objects.create(origin=AskOrigin.PEER, source=AskSource.OBLIGATION, origin_key="k")
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAsk.objects.create(origin=AskOrigin.DUTY, source=AskSource.OBLIGATION, origin_key="k")

    def test_the_database_never_lets_an_owner_ask_change_origin_or_hold_an_original_he_did_not_write(self) -> None:
        ask = filed_ask()
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAsk.objects.filter(pk=ask.pk).update(origin=AskOrigin.SCANNER, asker=None)
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.filter(ask=ask).update(author=Actor.LOOP)
        OwnerAskVersion.objects.filter(ask=ask).delete()
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskVersion.objects.create(
                ask=ask,
                number=1,
                text="x",
                kind=VersionKind.ORIGINAL,
                status=VersionStatus.IN_FORCE,
                author=Actor.AGENT,
            )

    def test_only_an_obligation_closes_on_the_loops_read_back_and_an_owner_ask_still_needs_his_proof(self) -> None:
        read_back = Evidence(RefKind.FILE, "/tmp/x", "sha256:abc")
        owners, obligation = ask_in(AskState.DELIVERED), raised_obligation()
        for step, evidence in ((AskState.PLANNED, Evidence(RefKind.NOTE, "plan")), (AskState.IN_FLIGHT, read_back)):
            obligation.advance(step, evidence, actor=Actor.AGENT)
        obligation.advance(AskState.DELIVERED, read_back, actor=Actor.AGENT)

        with pytest.raises(OwnerAskError, match="closed only with their proof"):
            owners.close_as_delivered(read_back)
        with pytest.raises(IntegrityError), transaction.atomic():
            OwnerAskEvent.objects.create(
                ask=owners,
                kind=EventKind.TRANSITION,
                from_state=AskState.DELIVERED,
                to_state=AskState.ACKNOWLEDGED,
                ref_kind=RefKind.FILE,
                ref="/tmp/x",
                observed="sha256:abc",
                actor=Actor.LOOP,
            )
        obligation.close_as_delivered(read_back)

        owners.refresh_from_db()
        obligation.refresh_from_db()
        assert (owners.state, obligation.state) == (AskState.DELIVERED, AskState.ACKNOWLEDGED)
        assert obligation.events.get(to_state=AskState.ACKNOWLEDGED).actor == Actor.LOOP


_SENTINELS = ("quokkaferry", "lumenbarge", "tessarine", "wobblethorn")
_OWNER_WORDS = (
    f"please {_SENTINELS[0]} the {_SENTINELS[1]} before the {_SENTINELS[2]} and keep the {_SENTINELS[3]} aside"
)
_TEXT_COLUMNS = {"CharField", "TextField", "JSONField"}


def _every_stored_string() -> list[str]:
    ledger = (OwnerAsk, OwnerAskVersion, OwnerAskMessage, OwnerAskEvent, OwnerAskDispatch)
    stored = [
        value if isinstance(value, str) else json.dumps(value)
        for model in ledger
        for field in model._meta.concrete_fields
        if field.get_internal_type() in _TEXT_COLUMNS
        for value in model.objects.values_list(field.name, flat=True)
    ]
    stored += Task.objects.values_list("execution_reason", flat=True)
    published = snapshot.path()
    return [*stored, *([published.read_text(encoding="utf-8")] if published.exists() else [])]


def _run_of(words: str, count: int) -> str:
    return " ".join(words.split()[:count])


def _sentinels_found() -> set[str]:
    stored = " ".join(_every_stored_string()).casefold()
    return {word for word in _SENTINELS if word in stored}


class TestTheOwnersWordsAreNeverStoredOnlyPointedAt(OwnerWithTheLoopOnTestCase):
    def test_no_stored_copy_of_the_owner_words_after_capture_file_propose_and_tick(self) -> None:
        owner_dm("1730000000.000500", text=_OWNER_WORDS)
        assert _sentinels_found() == set(), "the Slack capture stored the owner's words"

        message = OwnerAskMessage.objects.get(durable_key="slack:t3-teatree:1730000000.000500")
        summary = "the owner wants the first step moved ahead of the second, nothing else changes"
        asks("file", str(message.pk), "--summary", summary)
        ask = OwnerAsk.objects.get()
        asks("propose", str(ask.pk), "Move only the first step ahead.", "--kind", "narrow", "--summary", "step one")
        asks("need", str(ask.pk), "which step goes first?")
        DeferredQuestion.objects.get().apply_answer(_OWNER_WORDS, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        with core_agrees_on_the_owner():
            tick()

        assert _sentinels_found() == set(), "file, propose or tick stored the owner's words"
        message.refresh_from_db()
        assert (message.text_sha256, message.summary) == (digest(_OWNER_WORDS), summary)
        original, proposal = ask.versions.get(number=1), ask.versions.get(number=2)
        assert (original.status, original.summary, original.text_sha256) == (
            VersionStatus.IN_FORCE,
            summary,
            digest(_OWNER_WORDS),
        )
        assert (proposal.status, proposal.text) == (VersionStatus.PROPOSED, "Move only the first step ahead.")
        ask.refresh_from_db()
        brief = Task.objects.get(pk=ask.task_id).execution_reason
        assert "slack:t3-teatree:1730000000.000500" in brief
        assert summary in brief
        assert owner_words_verdict(f"> {_run_of(_OWNER_WORDS, 8)}").outcome == verbatim_paste.REPRODUCED
        assert owner_words_verdict("> the weekly report is due on friday before the planning call").outcome == (
            verbatim_paste.CLEAN
        )
