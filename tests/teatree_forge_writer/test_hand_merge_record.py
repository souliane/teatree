"""`ticket record-hand-merge` end to end on the default overlay: the board, the row and the writer's own ledger agree."""

import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import PullRequest, Ticket
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._forge_writer_kit import Seen
from tests._owner_verb_kit import FACTORY, OWNER, CountingForge, writer_with_owner_pool
from tests.void_merge_fixtures import human_operator

_IID = 593
_URL = f"https://gitlab.com/{FACTORY}/-/merge_requests/{_IID}"
_MERGED = "feedbeef" * 5
_PERSON = "alice"


def _record(ticket: Ticket, *, by: str = _PERSON, url: str = _URL) -> dict[str, object]:
    args = [str(ticket.pk), url, "--merged-sha", _MERGED, "--by", by]
    return cast("dict[str, object]", call_command("ticket", "record-hand-merge", *args))


@contextmanager
def _writer(forge: CountingForge) -> Generator[Seen]:
    with writer_with_owner_pool(forge) as (socket, seen), patch.dict(os.environ, {SOCKET_SETTING: socket}):
        yield seen


REFUSED = {
    "a person nobody registered": ({"by": "nobody"}, {}, "is not an active registered person"),
    "a writer that does not bear it out": ({}, {"state": "opened"}, "is not merged on the forge"),
}


class _HandMergeOnTheDefaultOverlay(TestCase):
    def setUp(self) -> None:
        self.enterContext(human_operator())
        self.enterContext(
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
                return_value=PrMergeState(
                    state="MERGED", merge_commit_oid=_MERGED, raw_merge_commit_oid=_MERGED, merged_by=OWNER
                ),
            )
        )
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=_PERSON, role=OperatorRole.COLLABORATOR, slack_id="U-A")
        self.ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, state=Ticket.State.CODED)
        PullRequest.objects.create(ticket=self.ticket, overlay=FACTORY_OVERLAY, url=_URL, repo=FACTORY, iid=str(_IID))

    def assert_untouched(self, seen: Seen | None) -> None:
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert PullRequest.objects.get(ticket=self.ticket).state == PullRequest.State.OPEN
        assert "forge_merge_evidence" not in (self.ticket.extra or {})
        assert seen is None or seen.recorded == []


class TestAHandMergeIsRecordedInTheWritersLedger(_HandMergeOnTheDefaultOverlay):
    def test_the_ticket_the_row_and_one_ledger_row_agree_and_a_second_run_adds_nothing(self) -> None:
        forge = CountingForge(state="merged", merge_commit_sha=_MERGED, merger=OWNER)
        with _writer(forge) as seen:
            first = _record(self.ticket)
            second = _record(self.ticket)

        (row,) = seen.recorded
        self.ticket.refresh_from_db()
        assert (first["changed"], second["changed"]) == (True, False)
        assert self.ticket.state == Ticket.State.MERGED
        assert PullRequest.objects.get(ticket=self.ticket).state == PullRequest.State.MERGED
        assert (row.kind, row.status, row.project, row.item) == ("merge", "recorded", FACTORY, f"merge_requests/{_IID}")
        assert json.loads(row.written_as)["recorded_by"] == _PERSON
        assert forge.writes == []

    def test_a_record_the_overlay_cannot_make_changes_nothing_on_the_board_or_in_the_ledger(self) -> None:
        for name, (asked, arranged, reason) in REFUSED.items():
            with self.subTest(name):
                forge = CountingForge(**({"state": "merged", "merge_commit_sha": _MERGED, "merger": OWNER} | arranged))
                with _writer(forge) as seen:
                    result = _record(self.ticket, **asked)

                assert reason in str(result["error"])
                self.assert_untouched(seen)

    def test_a_pull_request_on_another_forge_is_refused_and_changes_nothing(self) -> None:
        github_url = f"https://github.com/acme/widget/pull/{_IID}"
        github_ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, state=Ticket.State.CODED)
        PullRequest.objects.create(
            ticket=github_ticket, overlay=FACTORY_OVERLAY, url=github_url, repo="acme/widget", iid=str(_IID)
        )
        forge = CountingForge(state="merged", merge_commit_sha=_MERGED, merger=OWNER)
        with _writer(forge) as seen:
            result = _record(github_ticket, url=github_url)

        github_ticket.refresh_from_db()
        assert "the forge could not be read" in str(result["error"])
        assert github_ticket.state == Ticket.State.CODED
        assert "forge_merge_evidence" not in (github_ticket.extra or {})
        assert seen.recorded == []

    def test_a_venue_without_a_writer_is_refused_and_changes_nothing(self) -> None:
        with patch.dict(os.environ):
            os.environ.pop(SOCKET_SETTING, None)
            result = _record(self.ticket)

        assert "socket is not configured" in str(result["error"])
        self.assert_untouched(None)
