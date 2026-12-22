"""The board page + column poll partial render tickets grouped by FSM state."""

import gc
import html
import os
import re
import tracemalloc
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.review.code_review_wording import ticket_state_label
from teatree.core.review.pr_inventory import PrInventoryEntry, write_inventory
from teatree.dash.pr_board import PrBoard, PrBoardCard, PrBoardGroup
from teatree.dash.selectors import BOARD_COLUMNS, BOARD_PAGE_SIZE
from tests.factories import PullRequestFactory, TaskAttemptFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

State = Ticket.State

_NON_LOOPBACK = "203.0.113.7"

_HX_GET_RE = re.compile(r'id="board"[^>]*\shx-get="([^"]*)"', re.DOTALL)


_SECTION_RE = re.compile(
    r'<section class="ac-board-col" aria-labelledby="col-[^"]+"[^>]*>'
    r'<h3 class="ac-board-title"[^>]*>([^<]+)<(.*?)</section>',
    re.DOTALL,
)
_CARD_RE = re.compile(
    r'<article [^>]*id="pr-[0-9a-f]{16}"[^>]*data-pr-card="([^"]+)">(.*?)</article>',
    re.DOTALL,
)


def _column(body: str, state: str) -> str:
    """One lifecycle column's markup, found by the id ac-ui derives from its label."""
    marker = f'aria-labelledby="col-{slugify(ticket_state_label(state))}"'
    start = body.index(marker)
    return body[start : body.index("</section>", start)]


def test_pr_ref_is_a_link_when_the_forge_url_is_valid() -> None:
    card = PrBoardCard(
        dom_id="a" * 16,
        url="https://github.com/example/repo/pull/1",
        link_url="https://github.com/example/repo/pull/1",
        title="PR title",
        ref="example/repo!1",
        author="",
        age="1 h",
        created_at=None,
        ci="unknown",
        approvals="unknown",
        threads="unknown",
        last_activity="unknown",
        next_actor="Factory",
        next_action="Inspect",
        group="Blocked",
        ticket_id=None,
        draft=False,
        review_link="",
        review_age="unknown",
        review_reasks=0,
        review_due="unknown",
        work_agent="",
        work_since="",
        last_result="",
        enqueue_buttons=(),
    )
    html = render_to_string(
        "dash/sections/pr_columns.html",
        {"pr_board": PrBoard(groups=(PrBoardGroup("Blocked", (card,)),), total=1, inventory_warning="")},
    )
    assert '<a href="https://github.com/example/repo/pull/1"' in html
    assert "example/repo!1" in html


@dataclass(frozen=True, slots=True)
class _OpenPrs:
    entries: tuple[PrInventoryEntry, ...]
    refs_oldest_first: dict[str, list[str]]
    by_ref: dict[str, PrInventoryEntry]
    next_line: dict[str, str]


@contextmanager
def _inventory_dir() -> Generator[None]:
    with TemporaryDirectory() as root, patch.dict(os.environ, {"T3_DATA_DIR": root}):
        yield


@dataclass(frozen=True, slots=True)
class _GroupPlan:
    reason: str
    ci: str
    approvals: str
    next_task: str
    actor: str
    shown_action: str


_KEYSTONE = "Merge it"
_CHECKS = {"green": "Checks pass", "pending": "Checks run", "red": "Checks fail"}
_ACTORS = {"You": "", "Factory": "TeaTree: ", "Reviewer": "A colleague: "}
_PLAN = {
    "Needs you": _GroupPlan("mergeable_awaiting_review", "green", "unknown", "Request independent review", "You", ""),
    "Waiting on colleagues": _GroupPlan(
        "", "green", "awaiting approval", "Review or merge PR", "Reviewer", "Await approvals (awaiting approval)"
    ),
    "Factory working": _GroupPlan("ci_pending", "pending", "unknown", "Wait for CI to finish", "Factory", ""),
    "Ready to merge or merging": _GroupPlan("", "green", "approved", "Review or merge PR", "Factory", _KEYSTONE),
    "Blocked": _GroupPlan("ci_red", "red", "unknown", "Fix failing CI", "Factory", ""),
}


def _observed_pr(group: str, number: int, *, days_old: int, now: datetime) -> PrInventoryEntry:
    plan = _PLAN[group]
    return PrInventoryEntry(
        url=f"https://github.com/souliane/teatree/pull/{number}",
        repo="souliane/teatree",
        iid=number,
        title=f"{group} PR {number}",
        created_at=(now - timedelta(days=days_old)).isoformat(),
        updated_at=(now - timedelta(hours=number)).isoformat(),
        next_task=plan.next_task,
        decision="skip",
        ci=plan.ci,
        approvals=plan.approvals,
        threads="0 unresolved" if group == "Ready to merge or merging" else "unknown",
        draft=False,
        reason=plan.reason,
        owned=True,
    )


def _seed_twenty_five_open_prs() -> _OpenPrs:
    """Five observed PRs per group; within a group the oldest PR has the highest number."""
    now = timezone.now()
    entries = tuple(
        _observed_pr(group, group_index * 5 + position + 1, days_old=3 + group_index * 5 + position, now=now)
        for group_index, group in enumerate(_PLAN)
        for position in range(5)
    )
    by_ref = {f"{entry.repo}!{entry.iid}": entry for entry in entries}
    refs = {
        group: sorted(
            (ref for ref, entry in by_ref.items() if entry.title.startswith(group)),
            key=lambda ref: by_ref[ref].created_at,
        )
        for group in _PLAN
    }
    next_line = {
        ref: f"Next:</span> <span>{_ACTORS[_PLAN[group].actor]}{_PLAN[group].shown_action or _PLAN[group].next_task}"
        for group, found in refs.items()
        for ref in found
    }
    return _OpenPrs(entries, refs, by_ref, next_line)


def _cards_by_group(body: str) -> dict[str, list[tuple[str, str]]]:
    return {name: _CARD_RE.findall(section) for name, section in _SECTION_RE.findall(body)}


class PrBoardAcceptanceTestCase(TestCase):
    def test_default_board_places_twenty_five_open_prs_in_their_groups_with_every_fact(self) -> None:
        expected = _seed_twenty_five_open_prs()

        with _inventory_dir():
            for number, entry in enumerate(expected.entries, start=1):
                if number % 2:
                    PullRequestFactory(
                        ticket=TicketFactory(state=State.PR_OPENED), url=entry.url, repo=entry.repo, iid=str(entry.iid)
                    )
            write_inventory("t3-teatree", list(expected.entries))
            response = self.client.get(reverse("dash:board"))

        body = response.content.decode()
        assert response.status_code == 200
        assert body.count("data-pr-card=") == 25
        cards = _cards_by_group(body)
        assert {group: [ref for ref, _ in found] for group, found in cards.items()} == expected.refs_oldest_first
        for refs in cards.values():
            for ref, card in refs:
                entry = expected.by_ref[ref]
                for fact in (
                    entry.title,
                    f'<h3 class="card-title"><a href="{entry.url}">{entry.title}</a></h3>',
                    ref,
                    _CHECKS[entry.ci],
                    f"<dd>{entry.approvals}</dd>",
                    f"<dd>{entry.threads}</dd>",
                    f" · open for {(timezone.now() - datetime.fromisoformat(entry.created_at)).days} d",
                    "<dt>Last activity</dt>",
                    expected.next_line[ref],
                ):
                    assert fact in card, f"{ref} lacks {fact!r}"

    def test_only_the_cards_that_need_you_are_marked_for_the_attention_pager(self) -> None:
        expected = _seed_twenty_five_open_prs()

        with _inventory_dir():
            write_inventory("t3-teatree", list(expected.entries))
            body = self.client.get(reverse("dash:board")).content.decode()

        sections = dict(_SECTION_RE.findall(body))
        assert {name for name, section in sections.items() if "data-ui-attention" in section} == {"Needs you"}
        assert sections["Needs you"].count("data-ui-attention") == 5
        assert "data-ui-walker" in body

    def test_pr_card_keeps_the_same_dom_identity_across_poll(self) -> None:
        PullRequestFactory(ticket=TicketFactory())
        first = self.client.get(reverse("dash:board")).content.decode()
        polled = self.client.get(reverse("dash:board_prs")).content.decode()
        match = re.search(r'id="(pr-[0-9a-f]{16})"', first)
        assert match is not None
        assert match.group(0) in polled

    def test_pr_card_offers_only_fsm_eligible_actions(self) -> None:
        ticket = TicketFactory(state=State.TESTED)
        PullRequestFactory(ticket=ticket)
        body = self.client.get(reverse("dash:board")).content.decode()
        assert "Review now" in body
        assert "Ship now" not in body

        ticket.state = State.SELF_REVIEWED
        ticket.save(update_fields=["state"])
        body = self.client.get(reverse("dash:board")).content.decode()
        assert "Review now" not in body
        assert "Ship now" in body

    def test_pr_cards_expose_review_wait_and_active_factory_work(self) -> None:
        waiting_ticket = TicketFactory(state=State.REVIEW_REQUESTED)
        waiting = PullRequestFactory(ticket=waiting_ticket)
        waiting_ticket.extra = {
            "prs": {waiting.url: {"review_permalink": "https://app.slack.com/archives/C1/p1234567890000000"}}
        }
        waiting_ticket.save(update_fields=["extra"])
        ReviewRequestPost.objects.create(
            mr_url=waiting.url,
            slack_channel_id="C1",
            slack_thread_ts="1234567890.000000",
            nag_count=2,
            last_nag_at=timezone.now() - timedelta(days=1),
        )
        working_ticket = TicketFactory(state=State.PR_OPENED)
        PullRequestFactory(ticket=working_ticket)
        task = TaskFactory(
            ticket=working_ticket,
            phase="coding",
            status=Task.Status.CLAIMED,
            claimed_by="agent-1",
            claimed_at=timezone.now() - timedelta(hours=2),
        )
        TaskAttemptFactory(task=task, exit_code=0, result={"summary": "tests passed"})

        body = self.client.get(reverse("dash:board")).content.decode()
        assert "Review request" in body
        assert "reminded 2 times" in body
        assert "Next reminder" in body
        assert "agent-1" in body
        assert "tests passed" in body

    def test_unlinked_open_pr_from_tick_inventory_has_age_and_next_task(self) -> None:
        entry = PrInventoryEntry(
            url="https://github.com/souliane/teatree/pull/5007",
            repo="souliane/teatree",
            iid=5007,
            title="Unlinked pull request",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-22T10:00:00Z",
            next_task="Run independent review",
            decision="flag_no_review",
            ci="unknown",
            approvals="unknown",
            threads="unknown",
            draft=False,
            owned=True,
        )
        with TemporaryDirectory() as root, patch.dict(os.environ, {"T3_DATA_DIR": root}):
            write_inventory("t3-teatree", [entry])
            body = self.client.get(reverse("dash:board")).content.decode()
        assert "Unlinked pull request" in body
        assert "Run independent review" in body
        assert "unknown" in body
        assert " · open for " in body

    def test_a_bad_snapshot_does_not_hide_good_pr_cards(self) -> None:
        entry = PrInventoryEntry(
            url="https://github.com/souliane/teatree/pull/5008",
            repo="souliane/teatree",
            iid=5008,
            title="Readable pull request",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-22T10:00:00Z",
            next_task="Run independent review",
            decision="flag_no_review",
            ci="unknown",
            approvals="unknown",
            threads="unknown",
            draft=False,
            owned=True,
        )
        with _inventory_dir():
            write_inventory("t3-teatree", [entry])
            bad = Path(os.environ["T3_DATA_DIR"]) / "pr-inventory" / "bad.json"
            bad.write_text("bad JSON", encoding="utf-8")
            body = self.client.get(reverse("dash:board")).content.decode()

        assert "Readable pull request" in body
        assert "1 source(s) could not be read" in body

    def test_pr_card_refuses_unsafe_external_links(self) -> None:
        url = "javascript:alert(1)"
        ticket = TicketFactory(extra={"prs": {url: {"state": "opened", "review_permalink": url}}})
        PullRequestFactory(ticket=ticket, url=url)

        body = self.client.get(reverse("dash:board")).content.decode()
        assert 'href="javascript:' not in body
        assert "Review request" not in body
        assert "data-pr-card=" in body

    def test_lifecycle_backlog_and_delivered_page_independently_in_batches_of_ten(self) -> None:
        backlog = [TicketFactory(state=State.NOT_STARTED) for _ in range(15)]
        delivered = [TicketFactory(state=State.DELIVERED) for _ in range(15)]

        first = self.client.get(reverse("dash:board_lifecycle")).content.decode()
        assert first.count("data-ticket=") == 20
        assert "page_not_started=1" in first
        assert "Next 50" not in first
        assert f'data-ticket="{backlog[-1].pk}"' in first
        assert f'data-ticket="{backlog[0].pk}"' not in first
        assert f'data-ticket="{delivered[0].pk}"' not in first
        assert _column(first, State.NOT_STARTED)
        assert _column(first, State.DELIVERED)

        second = self.client.get(reverse("dash:board_lifecycle"), {"page_not_started": "1"}).content.decode()
        assert f'data-ticket="{backlog[0].pk}"' in second
        assert f'data-ticket="{delivered[-1].pk}"' in second
        assert f'data-ticket="{delivered[0].pk}"' not in second

    def test_column_headings_and_collapsed_summary_count_all_rows(self) -> None:
        for _ in range(120):
            TicketFactory(state=State.NOT_STARTED)
        for _ in range(57):
            TicketFactory(state=State.IGNORED)

        body = self.client.get(reverse("dash:board_lifecycle"), {"ignored": "1"}).content.decode()

        assert "Show Not started (120)" in body
        assert re.search(r'Not started<span class="badge[^"]*">120<', _column(body, State.NOT_STARTED))
        assert re.search(r'[a-zA-Z]<span class="badge[^"]*">57<', _column(body, State.IGNORED))

    def test_focus_link_renders_a_card_beyond_the_first_page_and_keeps_it_on_poll(self) -> None:
        oldest = TicketFactory(state=State.NOT_STARTED)
        for _ in range(15):
            TicketFactory(state=State.NOT_STARTED)

        page = self.client.get(reverse("dash:board_lifecycle"), {"focus": oldest.pk}).content.decode()
        poll = self.client.get(reverse("dash:board_columns"), {"focus": oldest.pk}).content.decode()

        assert f'id="card-{oldest.pk}"' in page
        assert f'id="card-{oldest.pk}"' in poll
        assert "<details" not in _column(page, State.NOT_STARTED)
        assert f"focus={oldest.pk}" in page

    def test_a_visible_column_over_ten_pages_on_its_own_state_parameter(self) -> None:
        for _ in range(15):
            TicketFactory(state=State.WORK_STARTED)

        first = self.client.get(reverse("dash:board_lifecycle")).content.decode()
        second = self.client.get(reverse("dash:board_lifecycle"), {"page_work_started": "1"}).content.decode()

        assert first.count("data-ticket=") == 10
        assert "page_work_started=0" in second
        assert "page_work_started=1" in first
        assert second.count("data-ticket=") == 5
        poll = _HX_GET_RE.search(second)
        assert poll is not None
        assert parse_qs(urlsplit(poll.group(1)).query)["page_work_started"] == ["1"]

    def test_only_backlog_and_delivered_start_collapsed_and_a_later_page_opens_them(self) -> None:
        for _ in range(11):
            TicketFactory(state=State.NOT_STARTED)
        first = self.client.get(reverse("dash:board_lifecycle")).content.decode()
        paged = self.client.get(reverse("dash:board_lifecycle"), {"page_not_started": "1"}).content.decode()
        folded = [state for state in BOARD_COLUMNS if "<details" in _column(first, state)]

        assert folded == [State.NOT_STARTED, State.DELIVERED]
        assert '<details class="ac-board-fold" open>' in _column(paged, State.NOT_STARTED)
        assert '<details class="ac-board-fold">' in _column(paged, State.DELIVERED)

    def test_lifecycle_is_a_separate_board_tab(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED, short_description="lifecycle-only ticket")
        response = self.client.get(reverse("dash:board_lifecycle"))
        assert response.status_code == 200
        assert f'data-ticket="{ticket.pk}"' in response.content.decode()


class BoardPageTestCase(TestCase):
    def test_board_renders_and_lists_tickets(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED, short_description="a board ticket")
        resp = self.client.get(reverse("dash:board_lifecycle"))
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "a board ticket" in body
        assert f'data-ticket="{ticket.pk}"' in body

    def test_a_cancelled_task_renders_as_a_neutral_note_and_a_crash_as_an_error(self) -> None:
        cancelled = TicketFactory(state=State.CODED)
        TaskAttemptFactory(
            task=TaskFactory(ticket=cancelled, phase="testing", status=Task.Status.FAILED),
            error="cancelled: not needed, the change is on main",
        )
        crashed = TicketFactory(state=State.CODED)
        TaskAttemptFactory(
            task=TaskFactory(ticket=crashed, phase="testing", status=Task.Status.FAILED),
            error="Traceback (most recent call last): boom",
            exit_code=1,
        )

        body = self.client.get(reverse("dash:board_columns")).content.decode()

        cards = dict(re.findall(r'data-ticket="(\d+)"(.*?)</article>', body, re.DOTALL))
        assert not re.search(r"badge-(warning|error)", cards[str(cancelled.pk)])
        assert 'data-test="failure-chip"' in cards[str(cancelled.pk)]
        assert re.search(r"badge-(warning|error)", cards[str(crashed.pk)])

    def test_each_lifecycle_group_scrolls_sideways_in_its_own_region(self) -> None:
        body = self.client.get(reverse("dash:board_lifecycle")).content.decode()

        assert body.count('class="ac-board"') == 1
        assert body.count('class="ac-board-group"') == 4

    def test_columns_partial_renders_all_board_states(self) -> None:
        resp = self.client.get(reverse("dash:board_columns"))
        assert resp.status_code == 200
        body = resp.content.decode()
        for state in BOARD_COLUMNS:
            assert _column(body, state)

    def test_ignored_hidden_until_toggled(self) -> None:
        ignored = TicketFactory(state=State.IGNORED, short_description="abandoned one")
        default = self.client.get(reverse("dash:board_columns"))
        assert f'data-ticket="{ignored.pk}"' not in default.content.decode()
        toggled = self.client.get(reverse("dash:board_columns"), {"ignored": "1"})
        assert f'data-ticket="{ignored.pk}"' in toggled.content.decode()

    def test_focus_reveals_a_hidden_ticket_without_the_toggle(self) -> None:
        ignored = TicketFactory(state=State.IGNORED, short_description="hidden ticket")

        body = self.client.get(reverse("dash:board_columns"), {"focus": ignored.pk}).content.decode()

        assert f'data-ticket="{ignored.pk}"' in body
        assert _column(body, State.IGNORED)

    def test_ignored_toggle_keeps_every_spelling_bookmarks_already_use(self) -> None:
        ignored = TicketFactory(state=State.IGNORED, short_description="abandoned one")
        for spelling in ("1", "true", "on"):
            with self.subTest(spelling=spelling):
                body = self.client.get(reverse("dash:board_columns"), {"ignored": spelling}).content.decode()
                assert f'data-ticket="{ignored.pk}"' in body
        body = self.client.get(reverse("dash:board_columns"), {"ignored": "0"}).content.decode()
        assert f'data-ticket="{ignored.pk}"' not in body

    def test_the_board_has_no_overlay_filter_and_no_overlay_chip(self) -> None:
        shown = TicketFactory(state=State.WORK_STARTED, overlay="ovA", short_description="first card")
        other = TicketFactory(state=State.WORK_STARTED, overlay="ovB", short_description="second card")
        body = self.client.get(reverse("dash:board_columns"), {"overlay": "ovA"}).content.decode()
        assert f'data-ticket="{shown.pk}"' in body
        assert f'data-ticket="{other.pk}"' in body
        assert ">ovA</span>" not in body
        assert 'name="overlay"' not in self.client.get(reverse("dash:board_lifecycle")).content.decode()


class BoardCardIssueLinkTestCase(TestCase):
    """The card's id IS the forge link; a sentinel renders plain text."""

    def test_forge_ticket_renders_the_number_as_a_clickable_anchor(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED, issue_url="https://github.com/souliane/teatree/issues/3205")
        body = self.client.get(reverse("dash:board_columns")).content.decode()
        card = _card_fragment(body, ticket.pk)
        assert 'href="https://github.com/souliane/teatree/issues/3205"' in card
        assert "<span>#3205</span></a>" in card

    def test_sentinel_ticket_renders_no_anchor(self) -> None:
        ticket = TicketFactory(state=State.NOT_STARTED, issue_url="docs-refresh://t3-teatree/batch-1")
        body = self.client.get(reverse("dash:board_columns")).content.decode()
        card = _card_fragment(body, ticket.pk)
        assert "<a " not in card


def _card_fragment(body: str, ticket_id: int) -> str:
    """The ``<article>…</article>`` markup for one ticket's card."""
    start = body.index(f'data-ticket="{ticket_id}"')
    return body[start : body.index("</article>", start)]


class BoardPollUrlEncodingTestCase(TestCase):
    """DASH-5: the htmx poll URL URL-encodes filter values.

    A search text containing ``&``/``=``/``+``/``#`` round-trips through the 4-second
    poll instead of silently splitting into extra params or truncating.
    """

    def _poll_filters(self, **params: str) -> dict[str, list[str]]:
        resp = self.client.get(reverse("dash:board_lifecycle"), params)
        assert resp.status_code == 200
        match = _HX_GET_RE.search(resp.content.decode())
        assert match is not None, "board poll (hx-get on #board) not found"
        return parse_qs(urlsplit(html.unescape(match.group(1))).query)

    def test_special_chars_round_trip_through_poll_url(self) -> None:
        # Without encoding, `&` starts a new param, `=` splits a key/value, `+`
        # decodes to a space, and `#` starts a fragment — all corrupting the filter.
        parsed = self._poll_filters(text="a&b=c+d#e")
        assert parsed["text"] == ["a&b=c+d#e"]

    def test_plain_filters_still_carry_through(self) -> None:
        parsed = self._poll_filters(text="hello", role="author", kind="fix")
        assert parsed["text"] == ["hello"]
        assert parsed["role"] == ["author"]
        assert parsed["kind"] == ["fix"]


class BoardAccessGateTestCase(TestCase):
    """The board and its poll partials require an operator session."""

    def test_off_loopback_anonymous_board_page_is_refused(self) -> None:
        self.client.logout()
        resp = self.client.get(reverse("dash:board"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 302

    def test_off_loopback_anonymous_columns_poll_is_refused(self) -> None:
        self.client.logout()
        resp = self.client.get(reverse("dash:board_columns"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 302

    def test_off_loopback_anonymous_pr_poll_and_lifecycle_are_refused(self) -> None:
        self.client.logout()
        for route in ("dash:board_prs", "dash:board_lifecycle"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), REMOTE_ADDR=_NON_LOOPBACK)
                assert response.status_code == 302

    def test_loopback_board_page_still_serves(self) -> None:
        # 127.0.0.1 is the default test-client REMOTE_ADDR — the loopback bind the deploy relies on.
        assert self.client.get(reverse("dash:board")).status_code == 200

    def test_off_loopback_staff_user_passes_the_gate(self) -> None:
        staff = get_user_model().objects.create_user("boardstaff", password="x", is_staff=True)
        self.client.force_login(staff)
        resp = self.client.get(reverse("dash:board"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 200


class CardEnqueueButtonsTestCase(TestCase):
    """Prioritising a PR is a click on its card, not a raw DB query plus a CLI call."""

    def setUp(self) -> None:
        self.ticket = TicketFactory(state=State.WORK_STARTED)
        self.action = reverse("dash:task_action", args=[self.ticket.pk])

    def _card(self) -> str:
        return self.client.get(reverse("dash:board_columns")).content.decode()

    def test_the_card_hides_fsm_invalid_buttons(self) -> None:
        body = self._card()
        assert "Review now" not in body
        assert "Ship now" not in body

    def test_the_card_carries_valid_review_button(self) -> None:
        self.ticket.state = State.TESTED
        self.ticket.save(update_fields=["state"])
        body = self._card()
        assert f'hx-post="{self.action}"' in body
        assert "Review now" in body
        assert "Ship now" not in body

    def test_the_card_carries_valid_ship_button(self) -> None:
        self.ticket.state = State.SELF_REVIEWED
        self.ticket.save(update_fields=["state"])
        body = self._card()
        assert "Review now" not in body
        assert "Ship now" in body

    def test_the_reviewable_card_has_a_drawer_get_target(self) -> None:
        self.ticket.state = State.TESTED
        self.ticket.save(update_fields=["state"])
        card = self._card()
        assert "data-ui-card" in card
        assert 'hx-get="/dash/tickets/' in card

    def test_a_queued_phase_renders_disabled_with_its_reason(self) -> None:
        self.ticket.state = State.TESTED
        self.ticket.save(update_fields=["state"])
        task = TaskFactory(ticket=self.ticket, phase="reviewing", status=Task.Status.PENDING)
        body = self._card()
        assert "disabled" in body
        assert f"This is waiting already (TODO-{task.pk})." in body

    def test_the_card_offers_no_phase_beyond_the_two(self) -> None:
        body = self._card()
        for absent in ("Work out the scope", "Write the code", "Test now"):
            assert absent not in body, f"the card offers {absent!r} — that set belongs in the drawer"


#: Three groups of one page each with the page chrome fit; the same board's ninety cards in full do not.
_PAGED_BOARD_MAX_BYTES = 120_000
_HISTORY_GROWTH_MAX_BYTES = 2_000_000


def _seed_open_prs(count: int) -> None:
    """Open PRs dealt over three groups: a claimed task, a waiting review request, and a long owner question."""
    for index in range(count):
        ticket = TicketFactory(state=State.PR_OPENED)
        pr = PullRequestFactory(ticket=ticket)
        if index % 3 == 0:
            task = TaskFactory(ticket=ticket, status=Task.Status.CLAIMED, claimed_by="agent")
            TaskAttemptFactory(task=task, result={"summary": "ran"})
        elif index % 3 == 1:
            ReviewRequestPost.objects.create(
                mr_url=pr.url, overlay="t3-teatree", slack_channel_id="C1", slack_thread_ts=f"{index}.0"
            )
        else:
            DeferredQuestion.objects.create(question="Decide the merge window. " * 100, evidence={"pr_url": pr.url})


def _traced_peak(render: Callable[[], object]) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        render()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


class PrBoardBoundsTestCase(TestCase):
    def test_a_large_board_renders_one_page_per_group_and_pages_through_the_rest(self) -> None:
        per_group = 3 * BOARD_PAGE_SIZE
        _seed_open_prs(3 * per_group)

        with _inventory_dir():
            body = self.client.get(reverse("dash:board")).content.decode()
            shown = {name: [ref for ref, _ in cards] for name, cards in _cards_by_group(body).items() if cards}
            assert {name: len(refs) for name, refs in shown.items()} == dict.fromkeys(
                ("Needs you", "Waiting on colleagues", "Factory working"), BOARD_PAGE_SIZE
            )
            assert f"{3 * per_group} open pull requests" in body
            assert re.search(rf"Waiting on colleagues<span[^>]*>{per_group}<", body)
            assert len(body) < _PAGED_BOARD_MAX_BYTES, len(body)

            pager = re.search(r'aria-label="Waiting on colleagues pages">\s*<a [^>]*href="([^"]+)">Next 10</a>', body)
            assert pager is not None
            second = self.client.get(html.unescape(pager.group(1))).content.decode()
            poll = re.search(r'id="pr-board"\s+hx-get="([^"]+)"', second)
            assert poll is not None
            polled = self.client.get(html.unescape(poll.group(1))).content.decode()

        page_two = [ref for ref, _ in _cards_by_group(second)["Waiting on colleagues"]]
        assert len(page_two) == BOARD_PAGE_SIZE
        assert not set(page_two) & set(shown["Waiting on colleagues"])
        assert [ref for ref, _ in _cards_by_group(polled)["Waiting on colleagues"]] == page_two
        assert "Previous 10" in second

    def test_render_memory_does_not_grow_with_attempt_history_or_ticket_payload(self) -> None:
        _seed_open_prs(3 * BOARD_PAGE_SIZE)
        with _inventory_dir():
            self.client.get(reverse("dash:board"))
            lean = _traced_peak(lambda: self.client.get(reverse("dash:board")))
            payload = "x" * 50_000
            TaskAttempt.objects.bulk_create(
                TaskAttempt(task=task, result={"summary": "ran", "log": payload})
                for task in Task.objects.filter(status=Task.Status.CLAIMED)
                for _ in range(30)
            )
            Ticket.objects.update(extra={"notes": payload}, context=payload)
            loaded = _traced_peak(lambda: self.client.get(reverse("dash:board")))

        assert loaded - lean < _HISTORY_GROWTH_MAX_BYTES, (lean, loaded)
