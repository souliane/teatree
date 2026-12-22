from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.push.onto_approved_head import APPROVED_HEAD_PUSHES
from teatree.core.review.approved_head import NOTHING_TO_PUSH
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.pr_inventory import PrInventoryEntry, PrInventorySnapshot
from teatree.core.review.review_channel import reask_gap, reminder_schedule
from teatree.dash.pr_board import PrBoard, PrBoardCard, build_pr_board
from tests._expedite_kit import due_today
from tests._overlay_hooks import stub_overlay
from tests.factories import PullRequestFactory, TaskAttemptFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_UNVERIFIED_REASON = "Forge facts not verified by a recent tick"


def _group(board: PrBoard, name: str) -> list[str]:
    return [card.ref for group in board.groups if group.name == name for card in group.cards]


class PrBoardTestCase(TestCase):
    def setUp(self) -> None:
        inventory = patch("teatree.dash.pr_board.read_inventory", return_value=())
        inventory.start()
        self.addCleanup(inventory.stop)

    def test_owner_question_precedes_factory_task(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket)
        TaskFactory(ticket=ticket, phase="reviewing", status=Task.Status.PENDING)
        DeferredQuestion.objects.create(question="Approve the public post?", evidence={"pr_url": pr.url})

        board = build_pr_board()
        assert _group(board, "Needs you") == [f"{pr.repo}!{pr.iid}"]
        card = board.groups[0].cards[0]
        assert card.next_actor == "You"
        assert card.next_action == "Approve the public post?"

    def test_card_links_its_repo_ref_and_observed_title(self) -> None:
        pr = PullRequestFactory(repo="example/widget", iid=41, url="https://github.com/example/widget/pull/41")
        entry = _observed_entry(pr, title="Head fixes the retry")
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.ref, card.title, card.link_url) == ("example/widget!41", "Head fixes the retry", pr.url)

    def test_parked_task_owner_question_appears_on_its_pr(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket)
        task = TaskFactory(ticket=ticket, phase="shipping", status=Task.Status.PENDING)
        DeferredQuestion.objects.create(question="Choose the merge window?", parked_task=task)

        board = build_pr_board()
        assert _group(board, "Needs you") == [f"{pr.repo}!{pr.iid}"]
        assert board.groups[0].cards[0].next_action == "Choose the merge window?"

    def test_factory_task_and_waiting_review_are_separate(self) -> None:
        active_ticket = TicketFactory()
        active = PullRequestFactory(ticket=active_ticket)
        TaskFactory(ticket=active_ticket, phase="coding", status=Task.Status.CLAIMED)
        waiting = PullRequestFactory(ticket=TicketFactory())
        ReviewRequestPost.objects.create(mr_url=waiting.url, slack_channel_id="C1", slack_thread_ts="1.0")

        board = build_pr_board()
        assert _group(board, "Factory working") == [f"{active.repo}!{active.iid}"]
        assert _group(board, "Waiting on colleagues") == [f"{waiting.repo}!{waiting.iid}"]

    def test_active_factory_work_precedes_a_red_observed_blocker(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket)
        TaskFactory(ticket=ticket, phase="coding", status=Task.Status.CLAIMED)
        entry = _observed_entry(pr, ci="red", next_task="Fix failing CI")
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.group, card.next_actor) == ("Factory working", "Factory")

    def _approved_green_pr(self) -> PullRequest:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket, state=PullRequest.State.APPROVED)
        return PullRequest.objects.get(pk=pr.pk)

    def _observed(self, pr: PullRequest, *, age: timedelta) -> tuple[PrInventorySnapshot, ...]:
        entry = PrInventoryEntry(
            url=pr.url,
            repo=pr.repo,
            iid=pr.iid,
            title="Ready PR",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-02T10:00:00Z",
            next_task="Review or merge PR",
            decision="my_pr.open",
            ci="success",
            approvals="approved",
            threads="0 unresolved",
            draft=False,
        )
        return (PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now() - age, entries=(entry,)),)

    def test_own_scan_alone_cannot_verify_merge_readiness(self) -> None:
        pr = self._approved_green_pr()

        with patch("teatree.dash.pr_board.read_inventory", return_value=self._observed(pr, age=timedelta(minutes=2))):
            card = next(card for group in build_pr_board().groups for card in group.cards)

        assert card.group == "Blocked"
        assert (card.ci, card.approvals, card.threads) == ("success", "approved", "0 unresolved")
        assert card.title == "Ready PR"

    def test_approved_green_pr_with_a_stale_observation_is_blocked_not_ready(self) -> None:
        pr = self._approved_green_pr()

        with patch("teatree.dash.pr_board.read_inventory", return_value=self._observed(pr, age=timedelta(hours=2))):
            board = build_pr_board()
        card = next(card for group in board.groups for card in group.cards)

        assert card.group == "Blocked"
        assert card.next_actor == "Factory"
        assert card.next_action.startswith(_UNVERIFIED_REASON)
        assert "out of date" in board.inventory_warning

    def test_unverified_or_stale_snapshot_names_the_blocker_on_every_card(self) -> None:
        ready, waiting, pending = (PullRequestFactory(ticket=TicketFactory()) for _ in range(3))
        entries = (
            _observed_entry(ready, decision="merge", threads="0 unresolved"),
            _observed_entry(waiting, decision="skip", approvals="awaiting approval"),
            _observed_entry(pending, decision="skip", reason="ci_pending", ci="pending"),
        )
        snapshot = PrInventorySnapshot(
            overlay=ready.overlay, observed_at=timezone.now(), entries=entries, verified=False
        )

        for observation, warning in (
            (snapshot, "incomplete"),
            (replace(snapshot, verified=True, observed_at=timezone.now() - timedelta(hours=2)), "out of date"),
        ):
            with (
                self.subTest(warning=warning),
                patch("teatree.dash.pr_board.read_inventory", return_value=(observation,)),
            ):
                board = build_pr_board()
                cards = {card.url: card for group in board.groups for card in group.cards}
                assert warning in board.inventory_warning
                for pr in (ready, waiting, pending):
                    assert cards[pr.url].group == "Blocked"
                    assert cards[pr.url].next_actor == "Factory"
                    assert cards[pr.url].next_action.startswith(_UNVERIFIED_REASON)

    def test_owner_question_and_active_task_precede_unverified_blocker(self) -> None:
        owner = PullRequestFactory(ticket=TicketFactory())
        working = PullRequestFactory(ticket=TicketFactory())
        DeferredQuestion.objects.create(question="Approve the public post?", evidence={"pr_url": owner.url})
        TaskFactory(ticket=working.ticket, phase="coding", status=Task.Status.PENDING)
        snapshot = PrInventorySnapshot(
            overlay=owner.overlay,
            observed_at=timezone.now(),
            entries=(_observed_entry(owner), _observed_entry(working)),
            verified=False,
        )

        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            board = build_pr_board()

        cards = {card.url: card for group in board.groups for card in group.cards}
        assert (cards[owner.url].group, cards[owner.url].next_action) == ("Needs you", "Approve the public post?")
        assert (cards[working.url].group, cards[working.url].next_actor) == ("Factory working", "Factory")

    def test_sweep_reason_prevents_ready_even_with_green_checks_and_approvals(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory(), state=PullRequest.State.APPROVED)
        entry = _observed_entry(
            pr,
            decision="skip",
            reason="solo_overlay_no_review",
            next_task="Run independent review",
            threads="0 unresolved",
        )
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))

        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)

        assert (card.group, card.next_action) == ("Blocked", "Run independent review")

    def test_approved_green_pr_without_any_tick_observation_is_blocked_not_ready(self) -> None:
        self._approved_green_pr()

        card = next(card for group in build_pr_board().groups for card in group.cards)

        assert card.group == "Blocked"
        assert "could not be read" in card.next_action

    def test_failed_task_is_blocked_and_unknown_facts_are_explicit(self) -> None:
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket)
        task = TaskFactory(ticket=ticket, phase="shipping", status=Task.Status.FAILED)
        TaskAttemptFactory(task=task, error="merge check failed")

        board = build_pr_board()
        card = next(card for group in board.groups for card in group.cards)
        assert card.group == "Blocked"
        assert "merge check failed" in card.next_action
        assert card.ci == "unknown"
        assert card.approvals == "unknown"
        assert card.threads == "unknown"

    def test_complete_snapshot_removes_a_closed_pr_record(self) -> None:
        pr = PullRequestFactory(overlay="teatree")
        with patch(
            "teatree.dash.pr_board.read_inventory",
            return_value=(
                PrInventorySnapshot(
                    overlay="teatree", observed_at=timezone.now(), entries=(), watched_repos=(pr.repo,)
                ),
            ),
        ):
            board = build_pr_board()
        assert board.total == 0

    def test_fresh_sweep_does_not_hide_an_unwatched_repo(self) -> None:
        pr = PullRequestFactory(repo="other/repo")
        watched_pr = PullRequestFactory(repo="watched/repo")
        snapshot = PrInventorySnapshot(
            overlay=pr.overlay,
            observed_at=timezone.now(),
            entries=(_observed_entry(watched_pr),),
            watched_repos=("watched/repo",),
        )
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            board = build_pr_board()
        assert {card.url for group in board.groups for card in group.cards} == {pr.url, watched_pr.url}

    def test_fresh_sweep_matches_watched_repo_without_case_sensitivity(self) -> None:
        for recorded, watched in (("souliane/teatree", "Souliane/TeaTree"), ("Souliane/TeaTree", "souliane/teatree")):
            with self.subTest(recorded=recorded, watched=watched):
                pr = PullRequestFactory(repo=recorded)
                snapshot = PrInventorySnapshot(
                    overlay=pr.overlay, observed_at=timezone.now(), entries=(), watched_repos=(watched,)
                )
                with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
                    board = build_pr_board()
                assert board.total == 0
                pr.delete()

    def test_stale_empty_snapshot_never_hides_an_open_recorded_pr(self) -> None:
        pr = PullRequestFactory(overlay="teatree")
        stale = PrInventorySnapshot(
            overlay="teatree", observed_at=timezone.now() - timedelta(days=3), entries=(), watched_repos=(pr.repo,)
        )
        with patch("teatree.dash.pr_board.read_inventory", return_value=(stale,)):
            board = build_pr_board()
        assert [card.ref for group in board.groups for card in group.cards] == [f"{pr.repo}!{pr.iid}"]
        assert "out of date" in board.inventory_warning

    def test_unverified_empty_snapshot_never_hides_an_open_recorded_pr(self) -> None:
        pr = PullRequestFactory(overlay="teatree")
        unread = PrInventorySnapshot(
            overlay="teatree", observed_at=timezone.now(), entries=(), watched_repos=(pr.repo,), verified=False
        )
        with patch("teatree.dash.pr_board.read_inventory", return_value=(unread,)):
            board = build_pr_board()
        assert [card.url for group in board.groups for card in group.cards] == [pr.url]
        assert "incomplete" in board.inventory_warning

    def test_fresh_snapshot_taken_before_the_row_was_verified_does_not_hide_it(self) -> None:
        taken = timezone.now() - timedelta(minutes=5)
        newer = PullRequestFactory(overlay="teatree", create_verified_at=taken + timedelta(minutes=2))
        PullRequestFactory(overlay="teatree", create_verified_at=taken - timedelta(minutes=2))
        snapshot = PrInventorySnapshot(overlay="teatree", observed_at=taken, entries=(), watched_repos=(newer.repo,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            board = build_pr_board()
        assert [card.ref for group in board.groups for card in group.cards] == [f"{newer.repo}!{newer.iid}"]

    def test_owned_snapshot_adds_unwatched_pr_without_erasing_sweep_verdict(self) -> None:
        def entry(url: str, decision: str, next_task: str) -> PrInventoryEntry:
            return PrInventoryEntry(
                url=url,
                repo="souliane/teatree",
                iid=int(url.rsplit("/", 1)[-1]),
                title="Owned PR",
                created_at="2026-10-01T10:00:00Z",
                updated_at="2026-10-02T10:00:00Z",
                next_task=next_task,
                decision=decision,
                ci="unknown",
                approvals="unknown",
                threads="unknown",
                draft=False,
                owned=True,
            )

        shared = "https://github.com/souliane/teatree/pull/7"
        unwatched = "https://github.com/souliane/teatree/pull/8"
        sweep_shared = replace(entry(shared, "flag_conflict", "Fix merge conflict"), head_sha="a" * 40)
        own_shared = replace(
            entry(shared, "my_pr.open", "Inspect PR"),
            head_sha="a" * 40,
            approvals="approved",
            approvals_display="1/unknown (approved)",
            threads="2 unresolved",
        )
        snapshots = (
            PrInventorySnapshot(
                overlay="teatree",
                observed_at=timezone.now(),
                entries=(sweep_shared,),
            ),
            PrInventorySnapshot(
                overlay="own:teatree:github",
                observed_at=timezone.now(),
                entries=(own_shared, entry(unwatched, "my_pr.open", "Review PR")),
            ),
        )
        with patch("teatree.dash.pr_board.read_inventory", return_value=snapshots):
            board = build_pr_board()
        cards = {card.url: card for group in board.groups for card in group.cards}
        assert board.total == 2
        assert cards[shared].group == "Blocked"
        assert cards[shared].next_action == "Fix merge conflict"
        assert (cards[shared].approvals, cards[shared].threads) == ("1/unknown (approved)", "2 unresolved")
        assert cards[unwatched].next_action == "Review PR"

    def test_fresh_red_ci_blocks_an_approved_recorded_pr(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket, state=PullRequest.State.APPROVED)
        entry = PrInventoryEntry(
            url=pr.url,
            repo=pr.repo,
            iid=pr.iid,
            title="PR",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-02T10:00:00Z",
            next_task="Fix failed check",
            decision="ci_red",
            ci="red",
            approvals="unknown",
            threads="unknown",
            draft=False,
        )
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))

        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.ci == "red"
        assert card.group == "Blocked"
        assert "CI" in card.next_action

    def test_unknown_required_checks_block_even_when_approvals_are_pending(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(
            pr,
            decision="skip",
            reason="required_checks_indeterminate",
            next_task="Inspect required checks",
            ci="unknown",
            approvals="awaiting approval",
        )
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.group, card.next_action) == ("Blocked", "Inspect required checks")

    def test_recorded_findings_block_with_zero_forge_threads(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(
            pr,
            decision="my_pr.findings_to_fix",
            next_task="Fix review findings",
            threads="0 unresolved",
            approvals="awaiting approval",
        )
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.group, card.next_action) == ("Blocked", "Fix review findings")

    def test_own_draft_is_blocked_before_waiting_for_approvals(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(pr, draft=True, approvals="awaiting approval")
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.group, card.next_action) == ("Blocked", "Finish draft and request review")

    def test_uncleared_pr_waits_for_review_instead_of_claiming_factory_work(self) -> None:
        url = "https://github.com/souliane/teatree/pull/98"
        entry = PrInventoryEntry(
            url=url,
            repo="souliane/teatree",
            iid=98,
            title="Awaiting review",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-02T10:00:00Z",
            next_task="Obtain independent review and merge authorization",
            decision="skip",
            ci="success",
            approvals="unknown",
            threads="unknown",
            draft=False,
            reason="no_clear_for_head",
            owned=True,
        )
        snapshot = PrInventorySnapshot(overlay="teatree", observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.group == "Needs you"
        assert card.next_actor == "You"
        assert card.next_action == entry.next_task

    def test_reviewer_ticket_with_empty_cache_is_linked_by_pr_url(self) -> None:
        url = "https://github.com/souliane/teatree/pull/99"
        ticket = TicketFactory(issue_url=url, extra={})
        task = TaskFactory(ticket=ticket, phase="reviewing", status=Task.Status.PENDING)
        DeferredQuestion.objects.create(question="Can this review post go out?", parked_task=task)
        entry = PrInventoryEntry(
            url=url,
            repo="souliane/teatree",
            iid=99,
            title="Review PR",
            created_at="2026-10-01T10:00:00Z",
            updated_at="2026-10-02T10:00:00Z",
            next_task="Review PR",
            decision="my_pr.open",
            ci="success",
            approvals="unknown",
            threads="unknown",
            draft=False,
            owned=True,
        )
        snapshot = PrInventorySnapshot(overlay="own:teatree:github", observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.ticket_id == ticket.pk
        assert card.group == "Needs you"

    def test_only_the_instances_own_prs_are_cards(self) -> None:
        delivered = PullRequestFactory(ticket=TicketFactory())
        own, colleague, unknown, reviewed = (
            replace(_observed_entry(delivered), url=f"{delivered.url}0{iid}", iid=iid, owned=owned)
            for iid, owned in ((1, True), (2, False), (3, None), (4, False))
        )
        reviewer = TicketFactory(role=Ticket.Role.REVIEWER, issue_url=reviewed.url)
        TaskFactory(ticket=reviewer, phase="reviewing", status=Task.Status.PENDING)
        entries = (own, colleague, unknown, reviewed, _observed_entry(delivered, owned=False))
        snapshot = PrInventorySnapshot(overlay="teatree", observed_at=timezone.now(), entries=entries)
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            board = build_pr_board()
        assert sorted(card.url for group in board.groups for card in group.cards) == sorted((own.url, delivered.url))
        assert board.total == 2

    def test_an_own_pr_stays_a_card_while_the_sweep_read_another_head(self) -> None:
        own = _observed_entry(PullRequestFactory.build(), head_sha="a" * 40)
        sweep = replace(own, head_sha="b" * 40, owned=None, decision="skip")
        snapshots = (
            PrInventorySnapshot(overlay="own:teatree:github", observed_at=timezone.now(), entries=(own,)),
            PrInventorySnapshot(overlay="teatree", observed_at=timezone.now(), entries=(sweep,)),
        )
        with patch("teatree.dash.pr_board.read_inventory", return_value=snapshots):
            board = build_pr_board()
        assert [card.url for group in board.groups for card in group.cards] == [own.url]

    def test_ticket_cache_is_not_an_open_pr_source(self) -> None:
        open_url = "https://gitlab.example/org/repo/-/merge_requests/41"
        closed_url = "https://gitlab.example/org/repo/-/merge_requests/42"
        TicketFactory(
            extra={
                "prs": {
                    open_url: {"state": "opened", "title": "Open MR"},
                    closed_url: {"state": "closed", "title": "Closed MR"},
                }
            }
        )

        board = build_pr_board()
        urls = {card.url for group in board.groups for card in group.cards}
        assert open_url not in urls
        assert closed_url not in urls

    def test_unreadable_inventory_is_visible_and_recorded_pr_survives(self) -> None:
        pr = PullRequestFactory()
        with patch("teatree.dash.pr_board.read_inventory", side_effect=ValueError("bad inventory")):
            board = build_pr_board()
        assert "could not be read" in board.inventory_warning
        assert board.total == 1
        assert _group(board, "Blocked") == [f"{pr.repo}!{pr.iid}"]
        assert "could not be read" in board.groups[-1].cards[0].next_action


def _observed_entry(pr: PullRequest, **overrides: object) -> PrInventoryEntry:
    fields: dict[str, object] = {
        "url": pr.url,
        "repo": pr.repo,
        "iid": int(pr.iid),
        "title": "Observed PR",
        "created_at": "2026-10-01T10:00:00Z",
        "updated_at": "2026-10-02T10:00:00Z",
        "next_task": "Review or merge PR",
        "decision": "my_pr.open",
        "ci": "green",
        "approvals": "approved",
        "threads": "unknown",
        "draft": False,
        "owned": True,
    }
    return PrInventoryEntry(**{**fields, **overrides})


class PrBoardFreshObservationTestCase(TestCase):
    def setUp(self) -> None:
        inventory = patch("teatree.dash.pr_board.read_inventory", return_value=())
        inventory.start()
        self.addCleanup(inventory.stop)

    def _approved_recorded_pr(self) -> PullRequest:
        pr = PullRequestFactory(ticket=TicketFactory(), state=PullRequest.State.APPROVED)
        return PullRequest.objects.get(pk=pr.pk)

    def _card(self, pr: PullRequest, entry: PrInventoryEntry) -> PrBoardCard:
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            return next(card for group in build_pr_board().groups for card in group.cards)

    def test_fresh_observation_blocks_a_ready_claim_the_recorded_approval_would_make(self) -> None:
        cases = {
            "draft": ("Blocked", {"reason": "draft", "ci": "unknown", "draft": True}),
            "changes requested": ("Blocked", {"reason": "changes_requested", "ci": "unknown"}),
            "CI pending": ("Factory working", {"reason": "ci_pending", "ci": "pending", "approvals": "unknown"}),
        }
        for name, (group, overrides) in cases.items():
            with self.subTest(name):
                pr = self._approved_recorded_pr()
                card = self._card(pr, _observed_entry(pr, next_task=name, **overrides))
                assert card.group == group

    def test_fresh_approved_green_observation_is_ready(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr, decision="skip", threads="0 unresolved"))
        assert card.group == "Ready to merge or merging"
        assert (card.ci, card.approvals) == ("green", "approved")

    def test_green_approved_pr_with_unreadable_threads_is_not_ready(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr))
        assert (card.group, card.next_action) == ("Blocked", "Its review comments could not be read")

    def test_green_approved_pr_with_unresolved_threads_is_blocked(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr, threads="2 unresolved"))
        assert (card.group, card.next_action) == ("Blocked", "Resolve 2 unresolved thread(s)")

    def test_a_colleagues_pr_an_author_ticket_delivers_is_the_factorys_to_fix(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(pr, author="contributor", owned=False, ci="red", next_task="Fix failing CI")
        card = self._card(pr, entry)
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            html = self.client.get(reverse("dash:board")).content.decode()
        assert (card.group, card.next_actor, card.next_action, card.author) == (
            "Blocked",
            "Factory",
            "Fix failing CI",
            "contributor",
        )
        assert "<dt>Opened by</dt><dd>contributor</dd>" in html

    def test_green_approved_pr_without_merge_authorization_waits_for_review(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(
            pr,
            _observed_entry(
                pr, reason="no_clear_for_head", next_task="Obtain independent review and merge authorization"
            ),
        )
        assert (card.group, card.next_action) == (
            "Needs you",
            "Obtain independent review and merge authorization",
        )

    def test_uncleared_pr_behind_main_is_the_factorys_branch_update_not_the_owners(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(
            pr, _observed_entry(pr, reason="no_clear_for_head", next_task="Update PR branch against main")
        )
        assert (card.group, card.next_actor, card.next_action) == (
            "Blocked",
            "Factory",
            "Update PR branch against main",
        )

    def test_approved_green_draft_is_not_ready(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr, draft=True))
        assert card.draft
        assert card.group != "Ready to merge or merging"

    def test_a_pr_the_sweep_could_not_evaluate_is_blocked_whatever_its_review_state(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(
            pr,
            reason="evaluation_failed",
            decision="evaluation_failed",
            ci="unknown",
            approvals="awaiting approval",
            next_task="Inspect why the PR sweep could not evaluate this PR",
        )
        card = self._card(pr, entry)
        assert (card.group, card.next_action) == ("Blocked", entry.next_task)

    def test_card_shows_the_approval_count_of_required_and_the_unresolved_thread_count(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        entry = _observed_entry(
            pr, approvals="awaiting approval", approvals_display="1/2 (awaiting approval)", threads="3 unresolved"
        )
        card = self._card(pr, entry)
        assert (card.approvals, card.threads) == ("1/2 (awaiting approval)", "3 unresolved")

    def test_green_pr_awaiting_approval_waits_on_the_reviewer(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr, approvals="awaiting approval"))
        assert (card.group, card.next_actor) == ("Waiting on colleagues", "Reviewer")

    def test_green_own_pr_whose_approvals_are_unreadable_says_so_instead_of_naming_a_task(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory())
        card = self._card(pr, _observed_entry(pr, approvals="unknown"))
        assert (card.group, card.next_action) == ("Blocked", "Its approvals could not be read")

    def test_waiting_reviewer_thread_does_not_block_the_factory(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket)
        ReviewRequestPost.objects.create(mr_url=pr.url, slack_channel_id="C1", slack_thread_ts="1.0")
        entry = _observed_entry(pr, approvals="awaiting approval", threads="1 unresolved")
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.group != "Blocked"
        assert card.threads == "1 unresolved"


class PrBoardActionDetailsTestCase(TestCase):
    def setUp(self) -> None:
        inventory = patch("teatree.dash.pr_board.read_inventory", return_value=())
        inventory.start()
        self.addCleanup(inventory.stop)

    def test_red_ci_and_unresolved_threads_are_blocked_with_reasons(self) -> None:
        red_ticket = TicketFactory()
        red = PullRequestFactory(ticket=red_ticket)
        thread_ticket = TicketFactory()
        threaded = PullRequestFactory(ticket=thread_ticket)
        entries = (
            _observed_entry(red, ci="red", next_task="Fix failing CI"),
            _observed_entry(
                threaded,
                ci="green",
                approvals="approved",
                threads="1 unresolved",
                decision="my_pr.findings_to_fix",
                next_task="Fix review findings",
            ),
        )
        snapshot = PrInventorySnapshot(overlay=red.overlay, observed_at=timezone.now(), entries=entries)
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            board = build_pr_board()
        cards = {card.url: card for group in board.groups for card in group.cards}
        assert cards[red.url].group == "Blocked"
        assert "CI" in cards[red.url].next_action
        assert cards[threaded.url].group == "Blocked"
        assert cards[threaded.url].next_action == "Fix review findings"

    def test_unwritten_approval_ratio_is_unreadable_not_merge_ready(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket, state=PullRequest.State.APPROVED)
        entry = _observed_entry(pr, approvals="1/2")
        snapshot = PrInventorySnapshot(overlay=pr.overlay, observed_at=timezone.now(), entries=(entry,))
        with patch("teatree.dash.pr_board.read_inventory", return_value=(snapshot,)):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert (card.group, card.next_action) == ("Blocked", "Its approvals could not be read")

    def test_review_request_shows_link_age_reasks_and_due(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree")
        pr = PullRequestFactory(ticket=ticket, overlay="t3-teatree")
        ReviewRequestPost.objects.create(
            mr_url=pr.url,
            overlay="t3-teatree",
            slack_channel_id="C1",
            slack_thread_ts="1234567890.000000",
            nag_count=2,
            last_nag_at=timezone.now() - timedelta(days=1),
        )
        overlay = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.ENGINEERING)
        with patch("teatree.dash.pr_board.get_overlay", return_value=overlay):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.group == "Waiting on colleagues"
        assert card.review_link.endswith("p1234567890000000")
        assert card.review_reasks == 2
        assert card.review_due != "unknown"
        assert card.review_age != "unknown"

    def test_reask_due_uses_the_last_nag_clock(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree")
        pr = PullRequestFactory(ticket=ticket, overlay="t3-teatree")
        last_nag = timezone.now() - timedelta(hours=6)
        post = ReviewRequestPost.objects.create(
            mr_url=pr.url,
            overlay="t3-teatree",
            nag_count=2,
            last_nag_at=last_nag,
        )
        ReviewRequestPost.objects.filter(pk=post.pk).update(created_at=last_nag - timedelta(days=20))
        overlay = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.ENGINEERING)
        with patch("teatree.dash.pr_board.get_overlay", return_value=overlay):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        expected = last_nag + reask_gap(2)
        assert card.review_due == expected.strftime("%Y-%m-%d %H:%M UTC")

    def test_review_due_includes_only_open_peers_in_the_senders_thread(self) -> None:
        pr = PullRequestFactory(overlay="t3-teatree")
        coordinates = {"overlay": "t3-teatree", "slack_channel_id": "C1", "slack_thread_ts": "1234567890.000000"}
        post = ReviewRequestPost.objects.create(mr_url=pr.url, **coordinates)
        last_nag = timezone.now() - timedelta(hours=5)
        ReviewRequestPost.objects.create(
            mr_url="https://gitlab.example/team/app/-/merge_requests/100",
            **coordinates,
            last_nag_at=last_nag,
            nag_count=2,
        )
        for number, overrides in enumerate(
            ({"done_at": timezone.now()}, {"slack_channel_id": "C2"}, {"overlay": None}), start=101
        ):
            ReviewRequestPost.objects.create(
                mr_url=f"https://gitlab.example/team/app/-/merge_requests/{number}",
                **(coordinates | overrides),
                last_nag_at=last_nag,
                nag_count=6,
            )

        overlay = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.ENGINEERING)
        with patch("teatree.dash.pr_board.get_overlay", return_value=overlay):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        schedule = reminder_schedule(
            ReviewRequestPost.objects.open_thread(post), repo_owner=overlay.repo_owner_for_slug
        )
        assert schedule.due_at == last_nag + reask_gap(2)
        assert card.review_due == schedule.due_at.strftime("%Y-%m-%d %H:%M UTC")

    def test_an_expedited_devops_request_displays_the_shorter_first_interval(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", extra=due_today())
        pr = PullRequestFactory(ticket=ticket, overlay="t3-teatree")
        post = ReviewRequestPost.objects.create(mr_url=pr.url, overlay="t3-teatree")
        overlay = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.DEVOPS)
        with patch("teatree.dash.pr_board.get_overlay", return_value=overlay):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.review_due == (post.created_at + timedelta(hours=12)).strftime("%Y-%m-%d %H:%M UTC")

    def test_an_exhausted_devops_schedule_shows_the_owner_question_instead_of_a_re_ask(self) -> None:
        pr = PullRequestFactory(ticket=TicketFactory(overlay="t3-teatree"), overlay="t3-teatree")
        last_nag = timezone.now() - timedelta(days=1)
        ReviewRequestPost.objects.create(mr_url=pr.url, overlay="t3-teatree", nag_count=5, last_nag_at=last_nag)
        overlay = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.DEVOPS)
        with patch("teatree.dash.pr_board.get_overlay", return_value=overlay):
            card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.review_due.startswith("none, owner question due ")

    def test_factory_task_shows_agent_since_and_last_result(self) -> None:
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket)
        task = TaskFactory(
            ticket=ticket,
            phase="coding",
            status=Task.Status.CLAIMED,
            claimed_by="agent-1",
            claimed_at=timezone.now() - timedelta(hours=2),
        )
        TaskAttemptFactory(task=task, exit_code=0, result={"summary": "tests passed"})

        card = next(card for group in build_pr_board().groups for card in group.cards)
        assert card.group == "Factory working"
        assert card.work_agent == "agent-1"
        assert card.work_since == "2 h"
        assert "tests passed" in card.last_result

    def test_a_push_its_held_head_refused_is_the_cards_last_result(self) -> None:
        ticket = TicketFactory()
        pr = PullRequestFactory(ticket=ticket)
        held = f"{NOTHING_TO_PUSH}: a-colleague approved cccccccc, and a push would reset it"
        ticket.merge_extra(merge_into_dicts={APPROVED_HEAD_PUSHES: {pr.url: {"head": "c" * 40, "line": held}}})
        task = TaskFactory(ticket=ticket, phase="coding", status=Task.Status.CLAIMED, claimed_by="agent-1")
        TaskAttemptFactory(task=task, exit_code=0, result={"summary": "tests passed"})

        card = next(card for group in build_pr_board().groups for card in group.cards)

        assert card.last_result == held
