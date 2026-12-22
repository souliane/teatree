"""The merge-conflict judge: every merge request of ours owes a resolved conflict.

The rule is unconditional, so what these cases mostly pin is what the judge
must NOT filter out — a draft and a factory-reviewed repo are both fully covered,
and each is a filter a sibling surface legitimately applies, so each is a way the
sweep could quietly stop covering most of its subject.

The other half is the three-valued read. An unanswered merge state is neither a
conflict nor a clean merge, and the scanner is pinned to report it as neither —
with a green control alongside proving the fake CAN produce a conflict, so the
silence is the scanner's decision and not a broken harness.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import MergeConflictState, PrMergeState
from teatree.core.intake.forge_payload import head_sha, web_page_of
from teatree.core.models import PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.overlay import OverlayBase
from teatree.core.review.review_route import ReviewedByFactory, mr_url_is_reviewed_by_factory
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanner_factories import _mr_conflict_judge_for
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.mr_conflict import MrConflictJudge
from teatree.loop.scanners.my_prs import _str_field
from teatree.types import RawAPIDict
from tests._overlay_hooks import stub_overlay
from tests._own_merge_request_scope import OWNER_LOGIN, owners_merge_requests_in_scope
from tests.factories import planned_ticket
from tests.teatree_loop.test_scanners import FakeCodeHost

_SLUG = "org/repo"
_EXEMPT_SLUG = "devops/charts"
_SCOPE = ("https://github.com/org/", "https://github.com/devops/")
_OVERLAYS = "teatree.core.overlay_loader.get_all_overlays"


def _mr(pr_id: int, *, slug: str = _SLUG, sha: str = "", **payload: object) -> RawAPIDict:
    return {
        "number": pr_id,
        "title": f"MR {pr_id}",
        "html_url": f"https://github.com/{slug}/pull/{pr_id}",
        "head": {"sha": sha or f"{pr_id:040x}", "repo": {"full_name": slug}},
        **payload,
    }


def _conflicted() -> PrMergeState:
    return PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.CONFLICTED)


def _clean() -> PrMergeState:
    return PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.CLEAN)


def _unknown() -> PrMergeState:
    return PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.UNKNOWN)


def _scan(host: FakeCodeHost, judge: MrConflictJudge | None = None) -> list[ScanSignal]:
    """What the event reaction does for each of our merge requests: judge it."""
    judge = judge or _scanner(host)
    judged = (judge.judge(_str_field(pr, "web_url", "html_url"), pr) for pr in host.my_prs)
    return [signal for signal in judged if signal is not None]


def _opened_by_our_tickets(host: FakeCodeHost) -> FakeCodeHost:
    for pr in host.my_prs:
        url = _str_field(pr, "html_url")
        if not PullRequest.objects.filter(url=url).exists():
            owner = planned_ticket(issue_url=url.replace("/pull/", "/issues/"), state=Ticket.State.PR_OPENED)
            PullRequest.objects.create(ticket=owner, url=url, repo=_SLUG, iid=url.rsplit("/", 1)[1])
    return host


def _persist_fix_signals(host: FakeCodeHost) -> list[Task]:
    heads = {web_page_of(pr): head_sha(pr) for pr in host.my_prs}
    with patch("teatree.loop.fix_dispatch._live_head", side_effect=heads.__getitem__):
        return persist_agent_actions(dispatch(_scan(host)))


def _kinds(signals: list[ScanSignal]) -> list[str]:
    return [signal.kind for signal in signals]


def _scanner(host: FakeCodeHost) -> MrConflictJudge:
    return MrConflictJudge(host=host, allowed_url_prefixes=_SCOPE)


class _UnreadableReposOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return [_SLUG]

    def get_workspace_repos(self) -> list[str]:
        raise RuntimeError

    def get_provision_steps(self, worktree: object) -> list:
        _ = worktree
        return []


class TestItCoversEveryOpenMergeRequest(TestCase):
    """No review-policy filter narrows the walk — the rule applies to all of them."""

    def test_a_conflicted_draft_is_reported(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[_mr(1, draft=True, isDraft=True)],
            merge_state_by_pr={(_SLUG, 1): _conflicted()},
        )

        signals = _scan(host)

        assert _kinds(signals) == ["my_pr.conflicted"]

    def test_a_conflicted_merge_request_in_a_factory_reviewed_repo_is_reported(self) -> None:
        url = f"https://github.com/{_EXEMPT_SLUG}/pull/2"
        host = FakeCodeHost(
            user="alice",
            my_prs=[_mr(2, slug=_EXEMPT_SLUG)],
            merge_state_by_pr={(_EXEMPT_SLUG, 2): _conflicted()},
        )

        with patch(
            "teatree.core.review.review_route.review_route_for_slug", return_value=ReviewedByFactory.THE_FACTORY
        ):
            # The route must be real for the case to mean anything: if the repo were
            # not actually factory-reviewed, the scanner emitting would prove nothing.
            assert mr_url_is_reviewed_by_factory(url)
            signals = _scan(host)

        assert _kinds(signals) == ["my_pr.conflicted"]

    def test_a_clean_merge_request_is_silent(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(3)], merge_state_by_pr={(_SLUG, 3): _clean()})

        assert _scan(host) == []


class TestAnUnreadMergeStateIsNeitherConflictedNorClean(TestCase):
    """The third value is emitted as itself — never as a conflict, never as silence."""

    def test_an_unknown_merge_state_does_not_report_a_conflict(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(4)], merge_state_by_pr={(_SLUG, 4): _unknown()})

        signals = _scan(host)

        assert _kinds(signals) == ["my_pr.conflict_unknown"]

    def test_the_same_fake_does_report_a_conflict_when_the_forge_says_so(self) -> None:
        """The green control for the case above — the harness CAN emit a conflict."""
        host = FakeCodeHost(user="alice", my_prs=[_mr(4)], merge_state_by_pr={(_SLUG, 4): _conflicted()})

        signals = _scan(host)

        assert _kinds(signals) == ["my_pr.conflicted"]

    def test_a_raising_probe_is_unknown_not_clean(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(5)], raise_on_merge_state=RuntimeError("forge down"))

        assert _kinds(_scan(host)) == ["my_pr.conflict_unknown"]

    def test_an_unreadable_merge_state_dispatches_no_fix(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(6)], merge_state_by_pr={(_SLUG, 6): _unknown()})

        actions = dispatch(_scan(host))

        assert [action.kind for action in actions] == ["statusline"]


class TestTheDispatchedBriefCarriesTheBaseAnchorAndTheEscape(TestCase):
    """The fixer brief the factory mints for a conflict is anchored on both shas and names the way out."""

    _BASE = "ba5e0ff1ce" + "0" * 30

    def _brief(self, **hit: object) -> str:
        host = FakeCodeHost(user="alice", my_prs=[_mr(70, **hit)], merge_state_by_pr={(_SLUG, 70): _conflicted()})
        (task,) = _persist_fix_signals(_opened_by_our_tickets(host))
        return task.execution_reason

    def test_the_base_the_forge_reported_is_verified_at_in_the_brief(self) -> None:
        assert f"PR base: verified at {self._BASE}." in self._brief(base_sha=self._BASE)

    def test_a_forge_that_reported_no_base_says_so(self) -> None:
        assert "PR base: not read; read it first." in self._brief()

    def test_the_brief_names_the_recorded_escape(self) -> None:
        reason = self._brief(base_sha=self._BASE)
        assert "Recorded escape: none" not in reason
        assert "needs_user_input" in reason


class TestOneFixPerHead(TestCase):
    """Re-ticking a still-conflicted merge request must not re-dispatch its fix."""

    @staticmethod
    def _dispatch_and_persist(host: FakeCodeHost) -> list[Task]:
        return _persist_fix_signals(_opened_by_our_tickets(host))

    def test_two_ticks_on_the_same_head_dispatch_once(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(7)], merge_state_by_pr={(_SLUG, 7): _conflicted()})

        first = self._dispatch_and_persist(host)
        # The first task must be closed out, or the open-task guard — not the ledger —
        # would be what suppresses the second dispatch and the dedupe would be untested.
        Task.objects.update(status=Task.Status.COMPLETED)
        second = self._dispatch_and_persist(host)

        assert len(first) == 1
        assert second == []
        assert RedMrFixAttempt.objects.filter(kind=RedMrFixAttempt.Kind.MERGE_CONFLICT).count() == 1

    def test_a_new_head_after_a_push_dispatches_again(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(8)], merge_state_by_pr={(_SLUG, 8): _conflicted()})
        assert len(self._dispatch_and_persist(host)) == 1
        Task.objects.update(status=Task.Status.COMPLETED)

        host.my_prs = [_mr(8, sha="f" * 40)]
        second = self._dispatch_and_persist(host)

        assert len(second) == 1
        assert RedMrFixAttempt.objects.filter(kind=RedMrFixAttempt.Kind.MERGE_CONFLICT).count() == 2

    def test_the_scheduled_fix_merges_the_target_branch_rather_than_rebasing(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(9)], merge_state_by_pr={(_SLUG, 9): _conflicted()})

        task = self._dispatch_and_persist(host)[0]

        assert "MERGING the target branch" in task.execution_reason
        assert "never by rebasing" in task.execution_reason

    def test_a_conflict_does_not_consume_the_ci_fix_slot_at_the_same_head(self) -> None:
        """The two conditions are independent, so their ledger slots must be too."""
        url = f"https://github.com/{_SLUG}/pull/10"
        sha = f"{10:040x}"
        assert RedMrFixAttempt.claim(pr_url=url, head_sha=sha, kind=RedMrFixAttempt.Kind.CI_RED) is not None
        host = FakeCodeHost(user="alice", my_prs=[_mr(10)], merge_state_by_pr={(_SLUG, 10): _conflicted()})

        assert len(self._dispatch_and_persist(host)) == 1


class TestTheOwnersMergeRequestNoTicketOwnsIsTakenToResolveItsConflict(TestCase):
    def test_the_conflict_fix_lands_on_the_author_ticket_the_take_opens(self) -> None:
        url = f"https://github.com/{_SLUG}/pull/11"
        mine = _mr(11, user={"login": OWNER_LOGIN}, source_branch="owner/conflict")
        host = FakeCodeHost(user="alice", my_prs=[mine], merge_state_by_pr={(_SLUG, 11): _conflicted()})

        with owners_merge_requests_in_scope(_SLUG):
            (task,) = _persist_fix_signals(host)

        assert (task.ticket.issue_url, task.ticket.role, task.phase) == (url, Ticket.Role.AUTHOR, "debugging")


class TestTheJudgeIsBuiltPerHost(TestCase):
    def test_it_carries_the_backends_host_and_overlay(self) -> None:
        host = FakeCodeHost(user="alice")
        backend = OverlayBackends(name="t3-teatree", hosts=(host,), identities=("alice",))

        judge = _mr_conflict_judge_for(backend, host)

        assert (judge.host, judge.overlay_name) == (host, "t3-teatree")


class TestAnUnresolvedScopeReadsNothing(TestCase):
    """An empty scope is an unresolved one — never every merge request the credential can list."""

    def test_an_empty_scope_probes_nothing(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[_mr(40, slug="elsewhere/unrelated")],
            merge_state_by_pr={("elsewhere/unrelated", 40): _conflicted()},
        )

        assert _scan(host, MrConflictJudge(host=host, allowed_url_prefixes=())) == []
        assert host.fetch_pr_merge_state_calls == []

    def test_a_failing_repository_declaration_dispatches_no_debugging_task(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[_mr(41, slug="elsewhere/unrelated")],
            merge_state_by_pr={("elsewhere/unrelated", 41): _conflicted()},
        )
        backend = OverlayBackends(
            name="t3-teatree", hosts=(host,), identities=("alice",), overlay=_UnreadableReposOverlay()
        )

        persist_agent_actions(dispatch(_scan(host, _mr_conflict_judge_for(backend, host))))

        assert not Task.objects.exists()


def _disowns_colleagues(url: str, author: str) -> bool:
    _ = url
    return author == "a-colleague"


class TestAMergeRequestAnOverlayDisownsIsNotJudged(TestCase):
    """The author comes from the forge's own read; the overlay's hook decides whether the loop fixes it."""

    def _host(self) -> FakeCodeHost:
        return FakeCodeHost(
            user="alice",
            my_prs=[_mr(6), _mr(7), _mr(8)],
            merge_state_by_pr={(_SLUG, n): _conflicted() for n in (6, 7, 8)},
            ownership_by_pr={
                (_SLUG, 6): {"author": {"username": "a-colleague"}, "labels": []},
                (_SLUG, 8): {"author": {"username": "factory-bot"}, "labels": []},
            },
        )

    def test_a_colleagues_conflicted_merge_request_emits_nothing_and_ours_and_the_bots_still_emit(self) -> None:
        with patch(_OVERLAYS, return_value={"an-overlay": stub_overlay(not_ours_to_fix=_disowns_colleagues)}):
            signals = _scan(self._host())

        assert [signal.payload["url"] for signal in signals] == [f"https://github.com/{_SLUG}/pull/{n}" for n in (7, 8)]

    def test_without_the_hook_each_one_is_judged(self) -> None:
        with patch(_OVERLAYS, return_value={"an-overlay": stub_overlay()}):
            signals = _scan(self._host())

        assert _kinds(signals) == ["my_pr.conflicted"] * 3
