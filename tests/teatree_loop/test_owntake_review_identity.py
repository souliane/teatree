# test-path: cross-cutting — whose merge request it is, across the loop sweep, core review and the forge identities.
import os
from unittest.mock import patch

from django.utils import timezone

from teatree.core.models import PullRequest, Ticket
from teatree.core.review.pr_inventory import PrInventorySnapshot, merged_entries
from teatree.core.review.review_candidate import is_self_authored, prove_own_pr
from teatree.core.self_forge_identities import MergeRequestAuthor, OwnPrProof
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanners.pr_sweep_gitlab import _decode_mr
from tests.teatree_loop.own_mr_ship_harness import (
    BOT,
    MR_URL,
    OWNER,
    RED_FACTS,
    SLUG,
    Facts,
    Forge,
    merge_request,
    ship_scanner,
)
from tests.teatree_loop.test_own_mr_adoption import ListsEveryAuthor, _TakeCase


class OwnerAuthor(Forge):
    def get_pr_author(self, *, pr_url: str) -> str:
        return OWNER


class TestClassification(_TakeCase):
    owner_alias = False

    def test_the_readers_agree_on_the_login_the_host_just_returned(self) -> None:
        host = OwnerAuthor([])
        with patch("teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting", return_value={}):
            assert is_self_authored(MR_URL, host, ()) == prove_own_pr(MR_URL, host).own

    def test_the_company_token_alone_cannot_identify_a_colleague(self) -> None:
        with (
            patch.dict(os.environ, {MODE_SETTING: "company"}),
            patch("teatree.core.self_forge_identities._configured_aliases", return_value=()),
            patch("teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting", return_value={}),
        ):
            assert not OwnPrProof.for_author(MR_URL, OWNER, login=BOT).provably_a_colleagues

    def test_unreadable_mode_does_not_count_a_bot_as_its_owner(self) -> None:
        with patch.dict(os.environ, {MODE_SETTING: "unknown"}):
            assert MergeRequestAuthor.who_wrote(MR_URL, BOT, login=BOT) != MergeRequestAuthor.OWNER

    def test_a_partial_author_node_does_not_hide_the_login_from_review_or_sweep(self) -> None:
        pr = merge_request(author="", sha="a" * 40, merge_fields={"author": {"username": ""}, "user": {"login": OWNER}})
        scanner = ship_scanner(ListsEveryAuthor([pr]), verdict=lambda _: "pending", facts=Facts(RED_FACTS))
        snapshots: list[PrInventorySnapshot] = []
        scanner.inventory_writer = lambda key, entries: snapshots.append(
            PrInventorySnapshot(key, timezone.now(), tuple(entries))
        )

        scanner.scan()

        assert snapshots[0].entries[0].author == _decode_mr(slug=SLUG, raw=pr).author == OWNER


class TestRecordedReview(_TakeCase):
    def test_a_review_ticket_with_a_pr_row_becomes_the_author_ticket(self) -> None:
        reviewed = self.own_review_row()
        row = PullRequest.objects.record_opened(ticket=reviewed, url=MR_URL)
        self.tick()
        reviewed.refresh_from_db()
        assert reviewed.role == Ticket.Role.AUTHOR
        assert row is not None
        assert PullRequest.objects.get(url=MR_URL).pk == row.pk


class TestOverlayProof(_TakeCase):
    def test_a_ticketless_read_resolves_the_aliases_from_the_request_url(self) -> None:
        with patch(
            "teatree.core.self_forge_identities._configured_aliases",
            side_effect=lambda overlay: ("overlay-owner",) if overlay == "t3-teatree" else (),
        ):
            assert OwnPrProof.for_author(MR_URL, "overlay-owner", login="separate-token").provably_ours


class TestUnresolvedAuthorInInventory(_TakeCase):
    def test_a_listed_request_without_an_author_stays_unknown_across_both_snapshots(self) -> None:
        forge = ListsEveryAuthor([merge_request(author="", sha="a" * 40)])
        scanner = ship_scanner(forge, verdict=lambda _: "pending", facts=Facts(RED_FACTS))
        snapshots: list[PrInventorySnapshot] = []
        scanner.inventory_writer = lambda key, entries: snapshots.append(
            PrInventorySnapshot(key, timezone.now(), tuple(entries))
        )
        scanner.scan()
        (own,) = snapshots
        (entry,) = own.entries
        assert entry.owned is None
        sweep = PrInventorySnapshot("sweep", own.observed_at, (entry,))
        assert merged_entries((own, sweep))[MR_URL].owned is None
