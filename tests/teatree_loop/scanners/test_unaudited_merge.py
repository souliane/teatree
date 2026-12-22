from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

import teatree
from teatree.backends.gitlab.merge_rpc import _mr_endpoint
from teatree.backends.gitlab.merge_trains import train_join
from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, CodeHostBackend, PrMergeState
from teatree.core.models import EscalationRequest, MergeAudit, MergeClear, PullRequest
from teatree.core.models.pending_pull_request import UNAUDITED_MERGE_KIND
from teatree.forge_writes.request import classify
from teatree.loop.scanners.base import PartialScanError, ScanSignal
from teatree.loop.scanners.unaudited_merge import UnauditedMergeScanner, factory_merged
from teatree.loop.tick import TickReport, TickRequest, run_tick
from teatree.loop.unaudited_merge_alert import record_unaudited_merges
from teatree.messaging import NotifyResult, NotifyTransport
from teatree.ops.models import ForgeWrite
from teatree.types import ScannerError
from teatree.utils.repo_argument import project_endpoint
from tests._factory_merge import factory_sent_merge
from tests._source_activity_kit import declare_factory_logins
from tests.factories import TicketFactory

SLUG = "acme/widget"
OWNER = "owner"
BOT = "factory-bot"
HEAD = "a" * 40
MERGED = "b" * 40
NOW = datetime(2026, 10, 25, 12, 5, tzinfo=UTC)


@dataclass
class _Merge:
    pr_id: int = 17
    sha: str = MERGED
    merged_at: datetime = NOW - timedelta(minutes=5)
    merged_by: str = "operator"
    head: str = HEAD
    state: str = "MERGED"
    reported_at: str = ""
    title: str = "Add the export button"


@dataclass
class _Host:
    merges: list[_Merge] = field(default_factory=lambda: [_Merge()])
    merge_reads: list[int] = field(default_factory=list)
    listing_error: str = ""
    read_error: str = ""

    def list_merged_prs_since(self, *, repo: str, since: str) -> list[dict[str, object]]:
        assert repo == SLUG
        if self.listing_error:
            raise RuntimeError(self.listing_error)
        floor = datetime.fromisoformat(since)
        return [
            {"number": merge.pr_id, "html_url": f"https://github.com/{SLUG}/pull/{merge.pr_id}", "title": merge.title}
            for merge in self.merges
            if merge.merged_at >= floor
        ]

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        self.merge_reads.append(pr_id)
        if self.read_error:
            raise RuntimeError(self.read_error)
        merge = next(candidate for candidate in self.merges if candidate.pr_id == pr_id)
        return PrMergeState(
            state=merge.state,
            merge_commit_oid=merge.sha,
            merged_by=merge.merged_by,
            merged_at=merge.reported_at or merge.merged_at.isoformat(),
        )

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return next(candidate for candidate in self.merges if candidate.pr_id == pr_id).head


_GITLAB_MR = "https://gitlab.example.com/Example/Team/api/-/merge_requests/8"


class _GitLabHost(_Host):
    def list_merged_prs_since(self, *, repo: str, since: str) -> list[dict[str, object]]:
        assert repo == "example/team/api"
        return [{"iid": merge.pr_id, "web_url": _GITLAB_MR} for merge in self.merges]


def _scanner(host: _Host) -> UnauditedMergeScanner:
    return UnauditedMergeScanner(
        host=cast("CodeHostBackend", host), repos=(SLUG,), overlay="example", owner_logins=(OWNER,)
    )


def _delivered(signals: list[ScanSignal]) -> MagicMock:
    notify = MagicMock(return_value=NotifyResult(delivered=True, transport=NotifyTransport.PRIMARY))
    record_unaudited_merges(
        signals, notify=notify, compose=lambda facts: f"<{facts['pull_request_url']}|It> was merged with no audit."
    )
    return notify


def _audit(*, sha: str = MERGED, repo_slug: str = SLUG, pr_id: int = 17) -> None:
    clear = MergeClear.objects.create(
        pr_id=pr_id,
        slug=SLUG,
        reviewed_sha=HEAD,
        reviewer_identity="cold-reviewer",
        gh_verify_result="green",
        blast_class="docs",
    )
    MergeAudit.objects.create(clear=clear, merged_sha=sha, required_checks_status="green", repo_slug=repo_slug)


class TestUnauditedMergeScanner(TestCase):
    def setUp(self) -> None:
        for pr_id in (1, 2, 3, 17):
            factory_sent_merge(SLUG, pr_id)

    def _scan(self, host: _Host) -> list[ScanSignal]:
        return _scanner(host).scan(now=NOW)

    def test_hand_merge_without_audit_raises_one_alert(self) -> None:
        """Revert probe: treat every merge as audited and this goes red."""
        host = _Host()
        signals = self._scan(host)
        assert len(signals) == 1
        assert signals[0].kind == "merge.unaudited"
        assert signals[0].payload["merged_sha"] == MERGED
        assert signals[0].payload["merged_by"] == "operator"
        assert signals[0].payload["title"] == "Add the export button"
        assert signals[0].payload["merged_at"] == (NOW - timedelta(minutes=5)).isoformat()
        assert signals[0].payload["independent_review_at_head"] is False
        assert signals[0].payload["hold_at_head"] is False
        assert host.merge_reads == [17]

    def test_independent_review_and_hold_are_both_reported(self) -> None:
        review = SimpleNamespace(standing_merge_safe=(17, "reviewer"), held_verdicts=((18, "reviewer"),))
        with patch("teatree.loop.scanners.unaudited_merge.head_review_state", return_value=review):
            signal = self._scan(_Host())[0]
        assert signal.payload["independent_review_at_head"] is True
        assert signal.payload["hold_at_head"] is True

    def test_keystone_audited_merge_raises_nothing_and_costs_no_forge_read(self) -> None:
        """Mutant: drop the per-PR audit skip and the merge-state read happens."""
        _audit()
        host = _Host()
        assert self._scan(host) == []
        assert host.merge_reads == []

    def test_an_audit_without_a_repo_slug_hides_the_merge_by_sha_after_one_read(self) -> None:
        """Mutant: key the decision on the PR tie alone and a legacy blank-slug audit raises a false alert."""
        _audit(repo_slug="")
        host = _Host()
        assert self._scan(host) == []
        assert host.merge_reads == [17]

    def test_an_audit_for_another_merge_does_not_hide_this_one(self) -> None:
        _audit(sha="c" * 40, repo_slug="", pr_id=99)
        assert self._scan(_Host())[0].kind == "merge.unaudited"

    def test_a_merge_younger_than_the_record_grace_raises_nothing(self) -> None:
        """Mutant: no grace and a sanctioned merge scanned before its audit lands raises a false DM."""
        inside = _Host([_Merge(merged_at=NOW - timedelta(minutes=2))])
        outside = _Host([_Merge(merged_at=NOW - timedelta(minutes=4))])
        assert self._scan(inside) == []
        assert len(self._scan(outside)) == 1

    def test_only_merges_inside_the_48_hour_window_are_read(self) -> None:
        """Mutant: a wider window lists the 49-hour-old merge and raises a second alert."""
        host = _Host(
            [
                _Merge(pr_id=1, sha="1" * 40, merged_at=NOW - timedelta(hours=47)),
                _Merge(pr_id=2, sha="2" * 40, merged_at=NOW - timedelta(hours=49)),
            ]
        )
        assert [signal.payload["pr_id"] for signal in self._scan(host)] == [1]
        assert host.merge_reads == [1]

    def test_a_merge_the_factory_never_sent_raises_nothing_whoever_the_forge_names_as_its_merger(self) -> None:
        """Mutant: decide on the merger's login and a person merging under the factory's own account pages the owner."""
        for pr_id in (50, 51):
            PullRequest.objects.record_opened(ticket=TicketFactory(), url=f"https://github.com/{SLUG}/pull/{pr_id}")
        host = _Host([_Merge(pr_id=50, merged_by="owner"), _Merge(pr_id=51, sha="1" * 40, merged_by="colleague")])

        assert self._scan(host) == []

    def test_a_merge_the_forge_names_a_factory_bot_for_alerts_with_no_ledger_row(self) -> None:
        """Mutant: let a missing ledger row decide alone and a bot merge the ledger lost raises nothing."""
        declare_factory_logins(self, {"github.com": [BOT]})
        PullRequest.objects.record_opened(ticket=TicketFactory(), url=f"https://github.com/{SLUG}/pull/70")

        signals = self._scan(_Host([_Merge(pr_id=70, merged_by=BOT)]))

        assert [signal.payload["pr_id"] for signal in signals] == [70]
        _delivered(signals).assert_called_once()
        assert EscalationRequest.objects.get().status == EscalationRequest.Status.RECORDED

    def test_a_merge_under_the_owners_login_with_no_ledger_row_raises_nothing_beside_a_bot_merge_that_does(
        self,
    ) -> None:
        """Mutant: take any factory login as the merger and the owner's own merge by hand pages the owner."""
        declare_factory_logins(self, {"github.com": [OWNER, BOT]})
        for pr_id in (70, 71):
            PullRequest.objects.record_opened(ticket=TicketFactory(), url=f"https://github.com/{SLUG}/pull/{pr_id}")
        host = _Host([_Merge(pr_id=70, merged_by=BOT), _Merge(pr_id=71, sha="1" * 40, merged_by=OWNER)])

        assert [signal.payload["pr_id"] for signal in self._scan(host)] == [70]

    def test_a_bot_merge_with_no_owner_login_known_is_left_to_the_ledger(self) -> None:
        """Mutant: read an unknown owner as nobody and the owner's own hand merge, if the bot is them, pages them."""
        declare_factory_logins(self, {"github.com": [BOT]})
        PullRequest.objects.record_opened(ticket=TicketFactory(), url=f"https://github.com/{SLUG}/pull/70")
        host = cast("CodeHostBackend", _Host([_Merge(pr_id=70, merged_by=BOT)]))

        assert UnauditedMergeScanner(host=host, repos=(SLUG,), overlay="example", owner_logins=()).scan(now=NOW) == []

    def test_a_bot_merge_of_a_request_the_factory_does_not_deliver_raises_nothing(self) -> None:
        declare_factory_logins(self, {"github.com": [BOT]})

        assert self._scan(_Host([_Merge(pr_id=70, merged_by=BOT)])) == []

    def test_a_merge_write_the_forge_or_the_guard_turned_down_is_not_the_factorys_merge(self) -> None:
        """Mutant: count every ledger row and a refused attempt followed by a person's merge pages the owner."""
        factory_sent_merge(SLUG, 60, status=ForgeWrite.Status.REFUSED)
        factory_sent_merge(SLUG, 61, status=ForgeWrite.Status.FAILED)
        factory_sent_merge(SLUG, 62, status=ForgeWrite.Status.RESERVED)
        host = _Host([_Merge(pr_id=60), _Merge(pr_id=61, sha="1" * 40), _Merge(pr_id=62, sha="2" * 40)])

        assert [signal.payload["pr_id"] for signal in self._scan(host)] == [62]

    def test_a_merge_the_write_guard_records_from_the_backends_endpoints_is_the_factorys_merge(self) -> None:
        """Mutant: change the ledger's merge kind or path shape and a real factory merge stops alerting."""
        train, _payload = train_join(project_endpoint("Example/Team/API"), 8, sha=HEAD, squash=True)
        for method, endpoint in (("PUT", f"{_mr_endpoint('Example/Team/API', 8)}/merge"), ("POST", train)):
            with self.subTest(endpoint):
                ForgeWrite.objects.all().delete()
                ForgeWrite.objects.reserve(classify(method, endpoint), run_id="run", per_item_per_hour=9, per_day=99)

                assert factory_merged("example/team/api", 8)

    def test_a_merge_the_factory_sent_whose_merger_cannot_be_read_names_the_merger_unknown(self) -> None:
        [signal] = self._scan(_Host([_Merge(merged_by="")]))

        assert signal.payload["merged_by"] == "unknown"

    def test_a_merge_the_factory_never_sent_costs_no_forge_read(self) -> None:
        """Mutant: check the ledger after the merge-state read and every merged MR of the window costs two reads."""
        host = _Host([_Merge(pr_id=50), _Merge(pr_id=51, sha="1" * 40)])

        assert self._scan(host) == []
        assert host.merge_reads == []

    def test_a_merge_request_in_a_nested_gitlab_group_is_found_under_its_watched_slug(self) -> None:
        """The ledger's path and the watched slug must agree on a nested path, or every true alert goes silent."""
        factory_sent_merge("Example/Team/api", 8)
        host = _GitLabHost([_Merge(pr_id=8)])
        scanner = _scanner(host)
        scanner.repos = ("example/team/api",)

        assert [signal.payload["pr_id"] for signal in scanner.scan(now=NOW)] == [8]

    def test_an_unreadable_merge_fails_loud(self) -> None:
        cases = {
            "not-merged-state": _Host([_Merge(state="OPEN")]),
            "empty-merge-sha": _Host([_Merge(sha="")]),
            "unreadable-head": _Host([_Merge(head=HEAD_SHA_UNREADABLE)]),
            "empty-head": _Host([_Merge(head="")]),
            "unparsable-merge-time": _Host([_Merge(reported_at="yesterday")]),
            "merge-state-read-raises": _Host(read_error="boom"),
        }
        for label, host in cases.items():
            with self.subTest(label), pytest.raises(ScannerError, match="widget#17"):
                self._scan(host)

    def test_forge_listing_failure_fails_loud(self) -> None:
        with pytest.raises(ScannerError, match="forge unavailable"):
            self._scan(_Host(listing_error="forge unavailable"))

    def test_one_unreadable_merge_keeps_the_alerts_collected_for_the_others(self) -> None:
        host = _Host([_Merge(pr_id=1, sha="1" * 40), _Merge(pr_id=2, sha=""), _Merge(pr_id=3, sha="3" * 40)])
        with pytest.raises(PartialScanError, match=r"widget#2") as raised:
            self._scan(host)
        assert [signal.payload["pr_id"] for signal in raised.value.signals] == [1, 3]

    def _owed(self, *, overlay: str = "example", sha: str = MERGED) -> EscalationRequest:
        payload = {
            "slug": SLUG,
            "pr_id": 17,
            "url": f"https://github.com/{SLUG}/pull/17",
            "merged_sha": sha,
            "merged_by": "operator",
            "merged_at": "2026-10-20T12:00:00+00:00",
            "independent_review_at_head": False,
            "hold_at_head": False,
            "overlay": overlay,
        }
        return EscalationRequest.objects.create(
            situation_kind=UNAUDITED_MERGE_KIND,
            dedupe_marker=f"{UNAUDITED_MERGE_KIND}:{sha[:12]}",
            decision="",
            private_context={"signal": payload},
        )

    def test_an_alert_still_owed_is_named_even_when_the_merge_left_the_lookback_window(self) -> None:
        """Mutant: drop the owed-alerts pass and a model outage longer than the window loses the alert for good."""
        self._owed()
        host = _Host(merges=[])

        signals = self._scan(host)

        assert [signal.kind for signal in signals] == ["merge.unaudited"]
        assert signals[0].payload["merged_sha"] == MERGED

    def test_an_alert_still_owed_is_named_after_its_ledger_row_is_gone(self) -> None:
        """Mutant: decide again in the owed pass and a missing ledger row hides an alert the owner is still owed."""
        ForgeWrite.objects.all().delete()
        self._owed()

        assert [signal.payload["merged_sha"] for signal in self._scan(_Host(merges=[]))] == [MERGED]

    def test_an_alert_already_sent_or_settled_is_no_longer_named(self) -> None:
        sent = self._owed()
        sent.mark_recorded()
        assert self._scan(_Host(merges=[])) == []

        audited = self._owed(sha="c" * 40)
        _audit(sha="c" * 40)
        assert audited.status == EscalationRequest.Status.PENDING
        assert self._scan(_Host(merges=[])) == []

    def test_an_alert_owed_for_another_overlay_is_not_named_here(self) -> None:
        self._owed(overlay="another")

        assert self._scan(_Host(merges=[])) == []

    def test_a_merge_both_in_the_window_and_owed_is_named_once(self) -> None:
        self._owed()

        signals = self._scan(_Host())

        assert [signal.payload["merged_sha"] for signal in signals] == [MERGED]


class TestUnauditedMergeTick(TransactionTestCase):
    def _tick(self, host: _Host) -> tuple[TickReport, MagicMock]:
        with (
            TemporaryDirectory() as temporary,
            patch("teatree.loop.unaudited_merge_alert.notify_with_fallback") as notify,
            patch("teatree.loop.owner_card_composer.compose_alert", return_value="An alert the model worded."),
        ):
            for merge in host.merges:
                factory_sent_merge(SLUG, merge.pr_id)
            report = run_tick(TickRequest(scanners=[_scanner(host)]), statusline_path=Path(temporary) / "statusline")
        return report, notify

    def test_one_tick_sends_one_owner_alert_for_a_hand_merge(self) -> None:
        host = _Host([_Merge(merged_at=timezone.now() - timedelta(hours=1))])
        report, notify = self._tick(host)
        assert report.errors == {}
        assert [signal.kind for signal in report.signals] == ["merge.unaudited"]
        notify.assert_called_once()

    def test_an_unreadable_merge_is_reported_beside_the_alert_for_the_readable_one(self) -> None:
        recent = timezone.now() - timedelta(hours=1)
        host = _Host(
            [_Merge(pr_id=1, sha="1" * 40, merged_at=recent), _Merge(pr_id=2, sha="", merged_at=recent)],
        )
        report, notify = self._tick(host)
        assert list(report.errors) == ["unaudited_merge"]
        assert [signal.payload["pr_id"] for signal in report.signals] == [1]
        notify.assert_called_once()


def test_one_home_decides_whether_the_factory_made_a_merge() -> None:
    src = Path(teatree.__file__).parent

    def naming(token: str) -> list[str]:
        return sorted(str(path.relative_to(src)) for path in src.rglob("*.py") if token in path.read_text())

    assert naming("get_resolver(FACTORY_MERGED)") == ["loop/scanners/unaudited_merge.py"]
    assert naming("factory_merged(") == ["loop/scanners/unaudited_merge.py"]
    assert naming("delivery_tracked(") == [
        "core/models/owner_card_subject.py",
        "core/models/pull_request.py",
        "loop/scanners/unaudited_merge.py",
    ]
    assert naming("merge_sent") == ["ops/apps.py", "ops/models/forge_write.py"]
    assert naming("kind=MERGE") == ["ops/models/forge_write.py"]
