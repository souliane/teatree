"""The lifecycle board lists tickets, never the loops' own anchor rows; the rows still read as something when shown."""

import re

from django.urls import reverse

from teatree.core.forge_url import directive_impl_anchor
from teatree.core.models.ticket import Ticket
from teatree.dash.ticket_detail import build_ticket_detail
from teatree.utils.standing_conversation import standing_conversation_anchor
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_UMBRELLA = SYNTHETIC_LOOP_UMBRELLA_URL
_REAL_URL = "https://github.com/souliane/teatree/issues/3205"
_ANCHOR_URLS = (
    "backlog-sweep://t3-teatree",
    "dogfood-smoke://t3-teatree",
    "triage-assessor://t3-teatree",
    "weekly-post://weekly-feature-digest:2026-W48",
    f"{_UMBRELLA}#owner-ask=7",
    f"{_UMBRELLA}#directive=5",
    standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="@factory"),
)
_WORK_CARRYING_URLS = (
    "docs-refresh://t3-teatree/batch-1",
    "redcard://signal/7",
    "skill-drift://o/r/f.md",
    "answer://event/9",
    "future-loop://x",
    directive_impl_anchor(5),
)
_NOT_STARTED_COUNT = re.compile(
    r'id="col-not-started">(?:<span[^>]*></span>)?Not started<span class="badge[^"]*">(\d+)<'
)


def _make(issue_url: str, **fields: str) -> Ticket:
    return Ticket.objects.create(
        issue_url=issue_url, overlay="t3-teatree", role=Ticket.Role.AUTHOR, kind=Ticket.Kind.FEATURE, **fields
    )


class LoopAnchorRowsAreNotTicketsTestCase(TestCase):
    def _board(self, name: str, query: str = "") -> str:
        return self.client.get(reverse(name) + query, REMOTE_ADDR="127.0.0.1").content.decode()

    def test_anchor_rows_leave_the_not_started_lane_and_real_work_stays(self) -> None:
        anchors = [_make(url) for url in _ANCHOR_URLS]
        real = _make(_REAL_URL, short_description="a real ticket")
        carrying = [_make(url, short_description="carries work") for url in _WORK_CARRYING_URLS]

        for name in ("dash:board_lifecycle", "dash:board_columns"):
            for query in ("", "?ignored=1", f"?focus={anchors[0].pk}"):
                body = self._board(name, query)
                assert all(f'data-ticket="{anchor.pk}"' not in body for anchor in anchors), (name, query)
            body = self._board(name)
            assert f'data-ticket="{real.pk}"' in body
            assert all(f'data-ticket="{row.pk}"' in body for row in carrying)
            count = _NOT_STARTED_COUNT.search(body)
            assert count is not None
            assert count[1] == str(1 + len(carrying))

    def test_a_blank_anchor_row_reads_as_its_kind_in_the_drawer(self) -> None:
        anchor = _make("backlog-sweep://t3-teatree")

        detail = build_ticket_detail(anchor.pk)
        body = self.client.get(
            reverse("dash:ticket_drawer", args=[anchor.pk]), REMOTE_ADDR="127.0.0.1"
        ).content.decode()

        assert detail.short_description == "Loop anchor: backlog sweep (t3-teatree)"
        assert "(no description)" not in body
        assert "Loop anchor: backlog sweep (t3-teatree)" in body

    def test_a_stored_description_wins_over_the_computed_one(self) -> None:
        row = _make("backlog-sweep://t3-teatree", short_description="sweep the backlog")

        assert row.card_description == "sweep the backlog"
        assert _make("dogfood-smoke://t3-teatree").card_description == "Loop anchor: dogfood smoke (t3-teatree)"
        assert _make(_REAL_URL).card_description == ""
