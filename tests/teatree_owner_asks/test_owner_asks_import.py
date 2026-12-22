"""``asks import``: the hand-kept ledger and DM-born tickets enter the store once, at the state they can prove."""

import datetime as dt
import json
import tempfile
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskSource, AskState, VersionStatus
from teatree.owner_asks.markdown import parse_line
from teatree.owner_asks.owner_ask_pointer import digest, fingerprint_of
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_ask_kit import OWNER_SLACK_ID, asks, register_owner


def run_import(case: TestCase, rows: list[dict], *extra: str) -> str:
    directory = Path(case.enterContext(tempfile.TemporaryDirectory()))
    ledger = directory / "ledger.json"
    ledger.write_text(json.dumps({"asks": rows}))
    out = StringIO()
    call_command("asks", "import", "--file", str(ledger), *extra, stdout=out)
    return out.getvalue()


class TestTheLedgerEntersTheStoreOnce(TestCase):
    def setUp(self) -> None:
        register_owner()
        self.artefact = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "changelog.md"
        self.artefact.write_text("one changelog\n")

    WORDS = "Keep one changelog for all the changes of this week."

    def rows(self) -> list[dict]:
        return [
            {"text": self.WORDS, "summary": "sum: one changelog", "state": "in_flight"},
            {
                "text": "Report weekly.",
                "summary": "sum: weekly report",
                "state": "delivered",
                "evidence": [{"kind": "file", "ref": str(self.artefact)}],
            },
            {
                "text": "Never drop a request.",
                "summary": "sum: never drop a request",
                "state": "delivered",
                "evidence": [{"kind": "file", "ref": "/missing/x"}],
            },
            {"text": "An old thing.", "summary": "sum: an old thing", "state": "acknowledged"},
            {
                "text": "One changelog for all changes.",
                "summary": "sum: one changelog for all changes",
                "state": "planned",
                "changed_without_ok": "Only the order pages.",
                "change_kind": "narrow",
            },
        ]

    def test_two_rows_with_the_same_words_are_two_asks_and_a_second_import_adds_nothing(self) -> None:
        words = "Deploy current main to DEV."
        rows = [
            {
                "text": words,
                "summary": "sum: deploy",
                "state": "delivered",
                "evidence": [{"kind": "file", "ref": str(self.artefact)}],
            },
            {"text": words, "summary": "sum: deploy", "state": "asked"},
            {"text": f"{words}\n#2", "summary": "sum: deploy again", "state": "asked"},
        ]

        for _ in range(2):
            run_import(self, rows)

        assert sorted(OwnerAsk.objects.values_list("state", flat=True)) == [
            AskState.ASKED,
            AskState.ASKED,
            AskState.DELIVERED,
        ]

    def test_each_open_row_becomes_an_ask_at_the_state_it_can_prove_and_a_second_import_adds_nothing(self) -> None:
        for _ in range(2):
            run_import(self, self.rows())

        by_summary = {ask.in_force_version().summary: ask for ask in OwnerAsk.objects.all()}
        assert {summary: ask.state for summary, ask in by_summary.items()} == {
            "sum: one changelog": AskState.IN_FLIGHT,
            "sum: weekly report": AskState.DELIVERED,
            "sum: never drop a request": AskState.IN_FLIGHT,
            "sum: one changelog for all changes": AskState.PLANNED,
        }
        assert {ask.source for ask in by_summary.values()} == {AskSource.IMPORT}
        assert OwnerAskMessage.objects.filter(disposition=Disposition.FILED).count() == 4
        stored = OwnerAskMessage.objects.get(source_ref__endswith="#row1")
        assert stored.shingle_digests == list(fingerprint_of(self.WORDS).shingle_digests) != []

    def test_a_delivery_is_recorded_only_with_a_read_back_made_by_the_import_itself(self) -> None:
        run_import(self, self.rows())

        delivered = OwnerAsk.objects.get(state=AskState.DELIVERED)
        event = delivered.events.get(to_state=AskState.DELIVERED)
        assert (event.ref, event.observed.startswith("sha256:")) == (str(self.artefact), True)

    def test_a_change_nobody_approved_waits_as_a_proposal_and_the_owners_wording_stays_in_force(self) -> None:
        run_import(self, self.rows())

        ask = OwnerAsk.objects.get(versions__text="Only the order pages.")
        assert [(v.statement, v.status) for v in ask.versions.all()] == [
            ("sum: one changelog for all changes", VersionStatus.IN_FORCE),
            ("Only the order pages.", VersionStatus.PROPOSED),
        ]


class TestADmBornTicketEntersWithItsPointer(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_the_ticket_s_slack_origin_is_kept_as_a_pointer_and_filed_to_one_ask_linked_to_the_ticket(self) -> None:
        PendingChatInjection.record(
            channel="D0OWNER",
            slack_ts="1730000002.000100",
            text="  please keep the ledger honest ",
            overlay=FACTORY_OVERLAY,
            context=DmContext(user_id=OWNER_SLACK_ID),
        )
        OwnerAskMessage.objects.all().delete()
        ticket = Ticket.objects.create(
            issue_url=slack_conversation_anchor(channel="D0OWNER", slack_ts="1730000002.000100")
        )

        for _ in range(2):
            run_import(self, [], "--ticket", str(ticket.pk))

        message, ask = OwnerAskMessage.objects.get(), OwnerAsk.objects.get()
        assert (message.text_sha256, message.source_ref, message.ask) == (
            digest("  please keep the ledger honest "),
            "slack:t3-teatree:1730000002.000100",
            ask,
        )
        assert (ask.ticket, ask.in_force_version().summary) == (
            ticket,
            f"the direct message that started ticket {ticket.pk}",
        )

    def test_a_message_already_filed_without_a_ticket_gets_the_ticket_linked_by_the_import(self) -> None:
        PendingChatInjection.record(
            channel="D0OWNER",
            slack_ts="1730000003.000100",
            text="please keep the ledger honest",
            overlay=FACTORY_OVERLAY,
            context=DmContext(user_id=OWNER_SLACK_ID),
        )
        ask = OwnerAskMessage.objects.get().file(summary="sum: keep the ledger honest")
        ticket = Ticket.objects.create(
            issue_url=slack_conversation_anchor(channel="D0OWNER", slack_ts="1730000003.000100")
        )

        run_import(self, [], "--ticket", str(ticket.pk))

        ask.refresh_from_db()
        assert (OwnerAsk.objects.count(), ask.ticket) == (1, ticket)

    def test_a_ticket_that_did_not_start_as_a_direct_message_is_refused(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/5"
        )

        with pytest.raises(CommandError, match="not born from a direct message"):
            run_import(self, [], "--ticket", str(ticket.pk))


class TestAnExportThatCannotBeTrustedIsRefusedWhole(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_a_file_that_is_not_a_ledger_or_a_row_that_is_not_an_ask_imports_nothing(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broken = directory / "broken.json"
        broken.write_text("{not json")
        no_list = directory / "no-list.json"
        no_list.write_text(json.dumps({"asks": "nope"}))

        for path, reason in (
            (broken, "not a ledger export"),
            (no_list, "not a list"),
            (directory / "gone.json", "gone"),
        ):
            with pytest.raises(CommandError, match=reason):
                call_command("asks", "import", "--file", str(path), stdout=StringIO())
        for row, reason in (
            ({"state": "asked"}, "no text"),
            ({"text": "x", "state": "someday", "summary": "s"}, "no known state"),
            ({"text": "x", "state": "asked"}, "no summary"),
        ):
            with pytest.raises(CommandError, match=reason):
                run_import(self, [{"text": "stored first", "summary": "s", "state": "asked"}, row])

        assert not OwnerAsk.objects.exists()

    def test_a_row_with_an_unknown_change_kind_or_evidence_that_is_no_list_of_references_imports_nothing(self) -> None:
        for row, reason in (
            (
                {"text": "x", "summary": "s", "state": "planned", "changed_without_ok": "y", "change_kind": "shrink"},
                "change_kind",
            ),
            ({"text": "x", "summary": "s", "state": "delivered", "evidence": {"kind": "file"}}, "evidence"),
            ({"text": "x", "summary": "s", "state": "delivered", "evidence": ["/tmp/x"]}, "evidence"),
        ):
            with self.subTest(reason=reason), pytest.raises(CommandError, match=reason):
                run_import(self, [{"text": "stored first", "summary": "s", "state": "asked"}, row])

        assert not OwnerAsk.objects.exists()

    def test_a_direct_message_ticket_whose_message_was_never_received_is_refused(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=slack_conversation_anchor(channel="D0OWNER", slack_ts="1730000009.000100")
        )

        with pytest.raises(CommandError, match="no direct message from a registered operator"):
            run_import(self, [], "--ticket", str(ticket.pk))


class TestMarkdownLedger(TestCase):
    def setUp(self) -> None:
        register_owner()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "ledger.md"

    def test_five_header_shapes_utc_day_and_edited_line_idempotency(self) -> None:
        self.path.write_text(
            "- 2026-11-09T10:13Z OWNER /loop: 'Finish synthetic task one'\n"
            '- 9 Nov ~08:29Z OWNER ASK: "Finish synthetic task two"\n'
            '- 9 Nov ~07:30Z, owner (note): "Finish synthetic task three"\n'
            '- 9 Nov ~07:33Z (owner, two messages): (a) "Finish synthetic task four" (b) "another ask"\n'
            "- 2026-11-09T10:17Z OWNER: 'Finish synthetic task five' -> pending\n"
            "- 8 Nov ~22:00Z OWNER ASK: 'Yesterday synthetic task'\n"
            "- 9 Nov ~01:00Z WORKER: 'Do not import this line'\n"
            "ordinary prose\n",
            encoding="utf-8",
        )
        options = ("import", "--markdown", str(self.path), "--day", "2026-11-09")
        assert (
            asks(*options, "--dry-run")[1].strip()
            == "lines read=8 entries matched=5 unfiled=0 already present=0 unrecognised owner bullets=0"
        )
        assert not OwnerAskMessage.objects.exists()
        assert (
            asks(*options)[1].strip()
            == "lines read=8 entries matched=5 unfiled=5 already present=0 unrecognised owner bullets=0"
        )
        assert (OwnerAsk.objects.count(), OwnerAskMessage.objects.unfiled().count()) == (0, 5)
        fifth = OwnerAskMessage.objects.get(text_sha256=digest("Finish synthetic task five"))
        assert fifth.source_ref == f"{self.path}#L5"
        assert fifth.captured_at.isoformat() == "2026-11-09T10:17:00+00:00"
        assert fifth.source == AskSource.IMPORT
        self.path.write_text(self.path.read_text().replace("-> pending", "-> completed later"))
        assert (
            asks(*options)[1].strip()
            == "lines read=8 entries matched=5 unfiled=0 already present=5 unrecognised owner bullets=0"
        )

    def test_a_bullet_naming_the_owner_with_an_unknown_header_is_counted_not_hidden(self) -> None:
        self.path.write_text(
            "- Tuesday owner: 'Synthetic unknown header'\n- 9 Nov ~07:30Z OWNER: 'Synthetic known header'\n",
            encoding="utf-8",
        )
        options = ("import", "--markdown", str(self.path), "--day", "2026-11-09", "--dry-run")

        expected = "lines read=2 entries matched=1 unfiled=0 already present=0 unrecognised owner bullets=1"
        assert asks(*options)[1].strip() == expected

    def test_missing_file_is_a_command_error(self) -> None:
        with pytest.raises(CommandError, match="cannot read"):
            asks("import", "--markdown", str(self.path), "--day", "2026-11-09")

    def test_duplicate_lines_are_counted_once_even_in_a_dry_run(self) -> None:
        line = "- 9 Nov ~07:30Z OWNER: 'Synthetic duplicate task'\n"
        self.path.write_text(line * 2)
        options = ("import", "--markdown", str(self.path), "--day", "2026-11-09")
        assert (
            asks(*options, "--dry-run")[1].strip()
            == "lines read=2 entries matched=2 unfiled=0 already present=1 unrecognised owner bullets=0"
        )
        assert (
            asks(*options)[1].strip()
            == "lines read=2 entries matched=2 unfiled=1 already present=1 unrecognised owner bullets=0"
        )
        assert (
            asks(*options, "--dry-run")[1].strip()
            == "lines read=2 entries matched=2 unfiled=0 already present=2 unrecognised owner bullets=0"
        )

    def test_import_options_refuse_ambiguous_or_invalid_input(self) -> None:
        for options in (
            ("--markdown", str(self.path)),
            ("--markdown", str(self.path), "--day", "yesterday"),
            ("--markdown", str(self.path), "--day", "2026-11-09", "--file", "other.json"),
            ("--day", "2026-11-09"),
            ("--dry-run",),
        ):
            with self.subTest(options=options), pytest.raises(CommandError):
                asks("import", *options)
        assert not OwnerAskMessage.objects.exists()


class TestMarkdownEdges(TestCase):
    def test_quote_selection_and_utc_conversion(self) -> None:
        cases = [
            ("- 9 Nov ~07:30Z OWNER: no quotation here", "no quotation here", "2026-11-09T07:30:00+00:00"),
            (
                "- 9 Nov ~07:30Z OWNER: no quotation here -> routed to a driver",
                "no quotation here",
                "2026-11-09T07:30:00+00:00",
            ),
            (
                "- 9 Nov ~07:30Z OWNER (second): 'Why????' -> the alert said something long",
                "Why????",
                "2026-11-09T07:30:00+00:00",
            ),
            (
                "- 9 Nov ~07:30Z OWNER: 'Please check the owners' requests' -> routed",
                "Please check the owners' requests",
                "2026-11-09T07:30:00+00:00",
            ),
            (
                "- 9 Nov ~07:30Z OWNER: 'Deploy' -> \"Finished task A\"",
                "Deploy",
                "2026-11-09T07:30:00+00:00",
            ),
            (
                "- 9 Nov ~07:30Z OWNER: \"it's wrong, don't do X\" and more",
                "it's wrong, don't do X",
                "2026-11-09T07:30:00+00:00",
            ),
            ("* 9 Nov 07:30Z OWNER: 'Synthetic starred task'", "Synthetic starred task", "2026-11-09T07:30:00+00:00"),
        ]
        for line, quote, at in cases:
            with self.subTest(line=line):
                entry = parse_line(line)
                assert entry is not None
                assert entry.quote == quote
                assert entry.captured_at == dt.datetime.fromisoformat(at)
                assert entry.durable_key.startswith("import:md:")

    def test_non_entries_are_ignored(self) -> None:
        cases = [
            "prose 9 Nov ~07:30Z OWNER: 'Synthetic task'",
            "- 9 Nov ~07:30Z OWNERS: 'Synthetic task'",
            "- no timestamp OWNER: 'Synthetic task'",
            "- 32 Nov ~07:30Z OWNER: 'Synthetic task'",
            "- 9 Xxx ~07:30Z OWNER: 'Synthetic task'",
            "- 2026-11-09T25:13Z OWNER: 'Synthetic task'",
        ]
        for line in cases:
            with self.subTest(line=line):
                assert parse_line(line) is None

    def test_a_single_quoted_quote_keeps_its_apostrophes(self) -> None:
        entry = parse_line("- 9 Nov ~07:30Z OWNER: 'Please don't forget task A'")

        assert entry is not None
        assert entry.quote == "Please don't forget task A"
