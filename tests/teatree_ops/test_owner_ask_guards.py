import hashlib
from collections.abc import Callable
from importlib import import_module

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.test import TestCase

from teatree.ops.models import Operator, OwnerAsk, OwnerAskEvent, OwnerAskMessage, OwnerAskVersion
from teatree.ops.models.owner_ask_vocabulary import AskOrigin, AskState
from tests.db_alias import private_databases

GUARDS = import_module("teatree.ops.migrations.0001_postgres_start").GUARDS
_GUARD_NAMES = {guard.name for guard in GUARDS}


def _guards_on(alias: str) -> tuple[set[str], set[str]]:
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'ops\\_%%'")
        triggers = {row[0] for row in cursor.fetchall()}
        cursor.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'ops\\_%%'")
        functions = {row[0] for row in cursor.fetchall()}
    return triggers, functions


class TestTheOwnerAskGuards(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner = Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0OWNER")

    def _ask(self, *, origin: str = AskOrigin.OWNER) -> OwnerAsk:
        asker = self.owner if origin == AskOrigin.OWNER else None
        return OwnerAsk.objects.create(asker=asker, source="cli", title="guarded", origin=origin)

    @staticmethod
    def _event(ask: OwnerAsk, *, to_state: str = AskState.PLANNED) -> OwnerAskEvent:
        return OwnerAskEvent.objects.create(
            ask=ask, kind="transition", from_state="asked", to_state=to_state, actor="agent"
        )

    @staticmethod
    def _closing_event(ask: OwnerAsk, *, actor: str, ref_kind: str, observed: str = "") -> OwnerAskEvent:
        loop_reads_back = actor == "loop"
        return OwnerAskEvent.objects.create(
            ask=ask,
            kind="transition",
            from_state="delivered" if loop_reads_back else "asked",
            to_state="acknowledged" if loop_reads_back else "withdrawn",
            actor=actor,
            ref_kind=ref_kind,
            ref="closing evidence",
            observed=observed,
        )

    @staticmethod
    def _version(ask: OwnerAsk, *, author: str, proof: str = "") -> OwnerAskVersion:
        text = "" if author == "owner" else "words"
        return OwnerAskVersion.objects.create(
            ask=ask,
            number=1,
            text=text,
            text_sha256=hashlib.sha256(text.encode()).hexdigest(),
            kind="original",
            status="in_force",
            author=author,
            accepted_proof_ref=proof,
        )

    def _refused(self, action: Callable[[], object], message: str) -> None:
        with self.assertRaisesMessage(IntegrityError, message), transaction.atomic():
            action()

    def test_every_guard_is_installed_as_a_function_and_a_trigger(self) -> None:
        assert _guards_on("default") == (_GUARD_NAMES, _GUARD_NAMES)

    def test_an_ask_is_born_asked(self) -> None:
        self._refused(
            lambda: OwnerAsk.objects.create(asker=self.owner, source="cli", title="t", state=AskState.PLANNED),
            "an ask is born asked",
        )

    def test_a_state_moves_only_with_its_evidence_event(self) -> None:
        ask = self._ask()

        self._refused(
            lambda: OwnerAsk.objects.filter(pk=ask.pk).update(state=AskState.PLANNED), "moves one step forward"
        )

        self._event(ask, to_state=AskState.PLANNED)
        OwnerAsk.objects.filter(pk=ask.pk).update(state=AskState.PLANNED)
        assert OwnerAsk.objects.get(pk=ask.pk).state == AskState.PLANNED

    def test_who_raised_an_ask_never_changes(self) -> None:
        ask = self._ask()

        self._refused(lambda: OwnerAsk.objects.filter(pk=ask.pk).update(origin="peer"), "who raised an ask")

    def test_a_recorded_event_is_never_rewritten(self) -> None:
        event = self._event(self._ask())

        self._refused(lambda: OwnerAskEvent.objects.filter(pk=event.pk).update(observed="rewritten"), "never rewritten")

    def test_only_the_owner_closes_an_ask_the_owner_raised(self) -> None:
        owners_ask, peers_ask = self._ask(), self._ask(origin=AskOrigin.PEER)

        self._refused(
            lambda: self._closing_event(owners_ask, actor="loop", ref_kind="forge_mr", observed="merged"),
            "only the owner closes an ask",
        )

        self._closing_event(owners_ask, actor="owner", ref_kind="owner_message")
        self._closing_event(peers_ask, actor="loop", ref_kind="forge_mr", observed="merged")

    def test_the_digest_of_the_owners_words_never_changes(self) -> None:
        message = OwnerAskMessage.objects.create(
            text_sha256="a" * 64, source="cli", durable_key="guard-digest", asker=self.owner
        )

        self._refused(
            lambda: OwnerAskMessage.objects.filter(pk=message.pk).update(text_sha256="b" * 64), "digest of the owner"
        )

        OwnerAskMessage.objects.filter(pk=message.pk).update(summary="a summary")

    def test_the_owners_ask_is_first_in_force_in_his_own_words(self) -> None:
        owners_ask, peers_ask = self._ask(), self._ask(origin=AskOrigin.PEER)

        self._refused(lambda: self._version(owners_ask, author="agent"), "in force in their words")

        self._version(peers_ask, author="agent")
        self._version(self._ask(), author="owner")
        self._version(self._ask(), author="agent", proof="owner_message:C1/1")

    def test_the_owners_ask_stays_in_force_in_his_own_words(self) -> None:
        version = self._version(self._ask(), author="owner")

        self._refused(lambda: OwnerAskVersion.objects.filter(pk=version.pk).update(author="agent"), "in their words")

    def test_the_words_of_a_version_and_their_digest_never_change(self) -> None:
        version = self._version(self._ask(origin=AskOrigin.PEER), author="agent")

        self._refused(
            lambda: OwnerAskVersion.objects.filter(pk=version.pk).update(text="other words"), "words and their digest"
        )

        OwnerAskVersion.objects.filter(pk=version.pk).update(summary="a summary")


@pytest.mark.usefixtures("django_db_setup")
class TestTheGuardsMigration:
    # Unapplies and reapplies ops on a private copy: ~10 s alone, over 60 s beside a second throttled worker.
    @pytest.mark.timeout(240)
    def test_unapplying_removes_every_guard_and_reapplying_restores_them(
        self, django_db_blocker: pytest.FixtureRequest
    ) -> None:
        with django_db_blocker.unblock(), private_databases() as new_alias:
            alias = new_alias()

            call_command("migrate", "ops", "zero", "--no-input", database=alias, verbosity=0)
            assert _guards_on(alias) == (set(), set())

            call_command("migrate", "ops", "--no-input", database=alias, verbosity=0)
            assert _guards_on(alias) == (_GUARD_NAMES, _GUARD_NAMES)
