"""Behaviour tests for the ONE unified issue-intake scanner.

The scanner is the discovery + claim half of the factory's intake. One assignee
query per factory identity feeds one top-down decision function; claims go
through the cross-instance fleet claim ref so a re-tick — or a concurrent
overlay — never double-dispatches the same issue.
"""

import datetime as dt
import os
from dataclasses import dataclass, field
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.github import GitHubCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.intake.factory_admission import resolve_umbrella_labels
from teatree.core.models import ImplementedIssueMarker, Ticket, UnclaimedIntakeCandidate, WaitingCandidate
from teatree.deployment_mode import AUTO_TICKETS_SETTING, MODE_SETTING
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.types import ForgeListing, RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

OWNER = "souliane"
COLLEAGUE = "trusted-colleague"
STRANGER = "random-user"
TRUSTED = (OWNER, COLLEAGUE)


@dataclass
class _Host:
    """Minimal CodeHostBackend stub — only the methods the scanner calls.

    ``authored`` seeds what the forge holds, keyed by handle only to read as the filer; the scanner's one candidate
    query is the assignee query, which answers with everything the forge holds, as the stub's user is the assignee.
    """

    user: str = OWNER
    authored: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    labeled: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    open_prs: list[RawAPIDict] = field(default_factory=list)
    merged_prs: list[RawAPIDict] = field(default_factory=list)
    related: dict[str, list[RawAPIDict]] = field(default_factory=dict)

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        return self.related.get(issue_url, [])

    #: The ``repo_slugs`` passed with each query — the repo-scope surface.
    queried_repo_slugs: list[tuple[str, ...]] = field(default_factory=list)
    #: Whether each open-PR fetch asked for the per-PR CI enrichment.
    enrich_requested: list[bool] = field(default_factory=list)

    def current_user(self) -> str:
        return self.user

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.queried_repo_slugs.append(repo_slugs)
        held = [issue for issues in (*self.authored.values(), *self.labeled.values()) for issue in issues]
        issues = [issue for issue in held if assignee in _assignee_handles(issue)]
        # Model the forge's ``repo:`` qualifier: a scoped query returns only issues
        # whose repo slug is in the requested set (an unscoped query returns all).
        if repo_slugs:
            issues = [issue for issue in issues if _issue_repo_slug(issue) in repo_slugs]
        return issues

    def list_my_prs(self, *, author: str, enrich: bool = True) -> list[RawAPIDict]:
        self.enrich_requested.append(enrich)
        _ = author
        return self.open_prs

    def list_my_merged_prs(self, *, author: str) -> list[RawAPIDict]:
        _ = author
        return self.merged_prs


def _assignee_handles(issue: RawAPIDict) -> list[str]:
    return [entry["username"] for entry in issue.get("assignees", [])]  # type: ignore[union-attr, index]


def _issue(
    url: str,
    *,
    author: str,
    labels: list[str] | None = None,
    state: str = "open",
    created_at: str = "",
    **extra: object,
) -> RawAPIDict:
    """A GitLab-shaped issue payload (``author.username`` is the author).

    *extra* overrides any payload field (``title``, ``description``, …) so a test that cares
    about one of them says so without growing this signature.
    """
    issue: RawAPIDict = {
        "web_url": url,
        "title": "do it",
        "labels": labels or [],
        "state": state,
        "author": {"username": author},
        "assignees": [{"username": OWNER}],
        "description": "",
        **extra,
    }
    if created_at:
        issue["created_at"] = created_at
    return issue


def _issue_repo_slug(issue: RawAPIDict) -> str:
    """``owner/repo`` parsed from a GitHub issue web URL (``.../owner/repo/issues/N``)."""
    parts = str(issue.get("web_url", "")).split("/")
    return "/".join(parts[3:5]) if len(parts) >= 6 else ""


class _PublicRepoTestCase(TestCase):
    """Every issue below lives on a PUBLIC repo — the strict, author-gated path.

    ``repo_is_internal`` is the visibility half of the shared classifier; pinning
    it False keeps the tests off the live ``gh``/``glab`` probe and on the branch
    that actually enforces author trust.
    """

    OVERLAY = "acme"
    LABEL = "auto-implement"
    URL_A = "https://github.com/souliane/teatree/issues/100"
    URL_B = "https://github.com/souliane/teatree/issues/101"

    def setUp(self) -> None:
        patcher = patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fleet = FleetClaimStub().install(self)

    def _scanner(self, host: _Host, **overrides: object) -> IssueIntakeScanner:
        kwargs: dict[str, object] = {
            "host": host,
            "overlay_name": self.OVERLAY,
            # Resolved, never a literal: the shipped marker set lives in defaults.toml
            # alone, so these tests exercise what the loop actually builds.
            "umbrella_labels": resolve_umbrella_labels(self.OVERLAY),
            "identities": (OWNER,),
            "factory_identities": (OWNER,),
        }
        kwargs.update(overrides)
        return IssueIntakeScanner(**kwargs)


class IssueIntakeUmbrellaTests(_PublicRepoTestCase):
    """An umbrella/epic row is never claimed — a bounded slot for an unbounded scope."""

    #: An epic's real shape: a members checklist, no acceptance criteria.
    EPIC_BODY = "## Why these are one thing\n\nHarness-owned red.\n\n## Members\n\n- [x] #3848\n- [x] #3892\n"
    BUG_BODY = "## Observed\n\nThe shard times out.\n\n## Acceptance\n\n- it does not.\n"

    def test_the_implementable_issue_is_claimed_and_the_epic_is_not(self) -> None:
        """The acceptance criterion: both filed by the owner, only the bounded one is claimed."""
        epic = _issue(self.URL_A, author=OWNER, labels=["epic"], title="Epic: CI-harness reliability")
        bug = _issue(self.URL_B, author=OWNER, description=self.BUG_BODY, title="shard times out")
        host = _Host(authored={OWNER: [epic, bug]})

        signals = self._scanner(host).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_B]
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_an_unlabelled_epic_is_declined_on_its_shape_alone(self) -> None:
        """The label convention is not load-bearing — the structural signal stands alone."""
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, description=self.EPIC_BODY)]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_a_declined_epic_is_not_recorded_as_a_waiting_candidate(self) -> None:
        """Waiting means "admissible, no budget" — a declined row is neither.

        ``can_claim=False`` is what makes this falsifiable: on a tick that claims
        nothing, an ADMITTED candidate is recorded as waiting, so a gate that never
        fired would leave the epic sitting in the queue as a witness.
        """
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, labels=["epic"])]})

        self._scanner(host, can_claim=False).scan()

        assert not UnclaimedIntakeCandidate.objects.filter(overlay=self.OVERLAY).exists()

    def test_an_overlay_configured_marker_replaces_the_shipped_set(self) -> None:
        rollup = _issue(self.URL_A, author=OWNER, labels=["roll-up"])
        shipped = _issue(self.URL_B, author=OWNER, labels=["epic"])
        host = _Host(authored={OWNER: [rollup, shipped]})

        signals = self._scanner(host, umbrella_labels=frozenset({"roll-up"})).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_B]


class IssueIntakeNeedsTriageGateTests(_PublicRepoTestCase):
    """``needs-triage`` HOLDS a trusted-author issue — the maintainer override stays in force.

    The maintainer applies ``needs-triage`` to withhold an issue from the autonomous
    factory until they have reviewed it. The scanner is the claim chokepoint, so the
    gate filters such issues out at selection time — never claimed, never dispatched,
    no marker row.
    """

    def test_needs_triage_holds_a_trusted_author_issue(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, labels=["needs-triage"])]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_needs_triage_does_not_starve_a_clean_sibling(self) -> None:
        host = _Host(
            authored={
                OWNER: [
                    _issue(self.URL_A, author=OWNER, labels=["needs-triage"]),
                    _issue(self.URL_B, author=OWNER),
                ]
            }
        )

        signals = self._scanner(host).scan()

        assert {s.payload["url"] for s in signals} == {self.URL_B}
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_dict_shaped_needs_triage_label_is_honoured(self) -> None:
        issue = _issue(self.URL_A, author=OWNER)
        issue["labels"] = [{"name": "needs-triage"}]
        host = _Host(authored={OWNER: [issue]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.exists()


class IssueIntakeExcludeLabelGateTests(_PublicRepoTestCase):
    """The overlay's ``exclude_labels`` HOLDS an issue on GitHub intake too.

    Before this the field was accepted, echoed back, and read by nobody on this path —
    the operator's reservation label bought no behaviour change at all.
    """

    def test_an_excluded_label_holds_a_trusted_author_issue(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, labels=["interactive-implementation"])]})

        scanner = self._scanner(host, exclude_labels=("interactive-implementation",))

        assert scanner.scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_an_excluded_label_does_not_starve_a_clean_sibling(self) -> None:
        host = _Host(
            authored={
                OWNER: [
                    _issue(self.URL_A, author=OWNER, labels=["interactive-implementation"]),
                    _issue(self.URL_B, author=OWNER),
                ]
            }
        )

        signals = self._scanner(host, exclude_labels=("interactive-implementation",)).scan()

        assert {s.payload["url"] for s in signals} == {self.URL_B}
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_dict_shaped_excluded_label_is_honoured(self) -> None:
        issue = _issue(self.URL_A, author=OWNER)
        issue["labels"] = [{"name": "on-hold"}]
        host = _Host(authored={OWNER: [issue]})

        assert self._scanner(host, exclude_labels=("on-hold",)).scan() == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_no_exclude_policy_claims_the_issue_as_before(self) -> None:
        """Back-compat: an overlay that set nothing keeps its earlier intake."""
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, labels=["on-hold"])]})

        signals = self._scanner(host).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_A]


class IssueIntakeClaimLifecycleTests(_PublicRepoTestCase):
    """Selection hygiene + claim idempotency, on the author-trust intake path."""

    def test_closed_issue_is_skipped(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER, state="closed")]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_missing_state_field_treated_as_open(self) -> None:
        issue = _issue(self.URL_A, author=OWNER)
        del issue["state"]
        host = _Host(authored={OWNER: [issue]})

        assert len(self._scanner(host).scan()) == 1

    def test_issue_without_url_is_skipped(self) -> None:
        host = _Host(authored={OWNER: [{"title": "no url", "labels": [], "user": {"login": OWNER}}]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_second_claim_of_same_issue_is_skipped(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        first = self._scanner(host).scan()
        second = self._scanner(host).scan()

        assert len(first) == 1
        assert second == []
        assert ImplementedIssueMarker.objects.filter(issue_url=self.URL_A, overlay=self.OVERLAY).count() == 1


class IssueIntakeStealthClaimTests(_PublicRepoTestCase):
    """In stealth the claim is the instance's own marker row: no claim ref is pushed, and a second claim still loses."""

    def test_the_claim_is_a_marker_with_no_ref_and_a_second_claim_is_skipped(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        with patch.dict(os.environ, {MODE_SETTING: "personal", AUTO_TICKETS_SETTING: "intake"}):
            first = self._scanner(host).scan()
            second = self._scanner(host).scan()

        marker = ImplementedIssueMarker.objects.get(issue_url=self.URL_A, overlay=self.OVERLAY)
        assert (len(first), second, marker.claim_ref_sha, self.fleet.held) == (1, [], "", set())


class IssueIntakeBudgetCapTests(_PublicRepoTestCase):
    """A single ``scan()`` claims at most ``max_concurrent - in_flight`` NEW issues.

    The factory only gates whether the scanner runs; without an in-loop cap the
    scan claims EVERY candidate in one tick, bursting the whole open backlog past
    the single-ticket budget. The cap stops the candidate loop the moment the
    live in-flight count reaches ``max_concurrent``.
    """

    def _n_owner_issues(self, count: int) -> _Host:
        issues = [_issue(f"https://github.com/souliane/teatree/issues/{200 + i}", author=OWNER) for i in range(count)]
        return _Host(authored={OWNER: issues})

    def test_max_concurrent_one_claims_a_single_issue(self) -> None:
        host = self._n_owner_issues(5)

        signals = self._scanner(host, max_concurrent=1).scan()

        assert len(signals) == 1
        assert ImplementedIssueMarker.objects.in_flight_count(self.OVERLAY) == 1

    def test_remaining_budget_accounts_for_already_in_flight(self) -> None:
        ImplementedIssueMarker.objects.claim("https://github.com/souliane/teatree/issues/1", overlay=self.OVERLAY)
        assert ImplementedIssueMarker.objects.in_flight_count(self.OVERLAY) == 1
        host = self._n_owner_issues(5)

        signals = self._scanner(host, max_concurrent=3).scan()

        assert len(signals) == 2
        assert ImplementedIssueMarker.objects.in_flight_count(self.OVERLAY) == 3

    def test_zero_cap_is_uncapped_and_claims_all_candidates(self) -> None:
        host = self._n_owner_issues(4)

        signals = self._scanner(host, max_concurrent=0).scan()

        assert len(signals) == 4


class IssueIntakeGovernorTests(_PublicRepoTestCase):
    """New intake also brakes when the headless-admission governor denies."""

    def test_governor_deny_brakes_new_intake(self) -> None:
        # A DENY reason from the admission governor stops the candidate loop even
        # when the static budget has room (the log names the reason).
        host = _Host(
            authored={OWNER: [_issue("https://github.com/souliane/teatree/issues/900", author=OWNER)]},
        )
        with patch(
            "teatree.core.agent_admission.agent_admission_denied_reason",
            return_value="congestion: headless pool saturated",
        ):
            signals = self._scanner(host, max_concurrent=0).scan()
        assert signals == []
        assert ImplementedIssueMarker.objects.in_flight_count(self.OVERLAY) == 0

    def test_governor_fail_open_leaves_intake_unchanged(self) -> None:
        # A None reason (fail-open) does not brake intake — the issue is claimed.
        host = _Host(
            authored={OWNER: [_issue("https://github.com/souliane/teatree/issues/901", author=OWNER)]},
        )
        with patch(
            "teatree.core.agent_admission.agent_admission_denied_reason",
            return_value=None,
        ):
            signals = self._scanner(host, max_concurrent=0).scan()
        assert len(signals) == 1


class IssueIntakeReadbackTests(_PublicRepoTestCase):
    """Pre-dispatch forge read-back: an already-PR'd trusted-author issue is NOT re-claimed.

    The local claim ledger cannot see another instance's work, so before claiming
    the scanner reads the forge for an existing ``<num>-*`` branch or a referencing
    open/merged PR and skips when found — closing most of the double-claim window.
    """

    def test_skips_claim_when_open_pr_branch_exists(self) -> None:
        host = _Host(
            authored={OWNER: [_issue(self.URL_A, author=OWNER)]},
            open_prs=[{"html_url": "https://github.com/souliane/teatree/pull/7", "head": {"ref": "100-feature-x"}}],
        )

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_skips_claim_when_merged_pr_closes_issue(self) -> None:
        host = _Host(
            authored={OWNER: [_issue(self.URL_A, author=OWNER)]},
            related={
                self.URL_A: [{"url": "https://github.com/souliane/teatree/pull/7", "state": "merged", "closes": True}]
            },
            merged_prs=[
                {"html_url": "https://github.com/souliane/teatree/pull/7", "head": {"ref": "x"}, "body": "Closes #100"}
            ],
        )

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_complete_author_listing_checks_each_issues_closing_relation(self) -> None:
        issue = "https://gitlab.com/team/work/-/issues/42"
        url = "https://gitlab.com/team/work/-/merge_requests/8"
        host = _Host(
            authored={OWNER: [_issue(issue, author=OWNER), _issue(self.URL_B, author=OWNER)]},
            merged_prs=[{"web_url": url, "description": "Closes #4, #42"}],
            related={issue: [{"url": url, "state": "merged", "closes": True}]},
        )

        assert [signal.payload["url"] for signal in self._scanner(host).scan()] == [self.URL_B]
        assert not ImplementedIssueMarker.objects.filter(issue_url=issue).exists()

    def test_malformed_github_merged_search_defers_intake(self) -> None:
        api = FakeGitHub()
        api.answer("GET", f"/search/issues?q=is%3Apr+is%3Amerged+author%3A{OWNER}&per_page=100", {})
        api.answer(
            "GET",
            f"/search/issues?q=is%3Apr+is%3Aopen+author%3A{OWNER}&per_page=100",
            {"total_count": 0, "items": [], "incomplete_results": False},
        )
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})
        listing = GitHubCodeHost(token=TOKEN).intake_request_listing

        with api.serving(), patch.object(host, "intake_request_listing", create=True, side_effect=listing):
            assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_an_open_search_hit_without_a_request_identity_defers_intake(self) -> None:
        api = FakeGitHub()
        api.answer(
            "GET",
            f"/search/issues?q=is%3Apr+is%3Amerged+author%3A{OWNER}&per_page=100",
            {"total_count": 0, "items": [], "incomplete_results": False},
        )
        api.answer(
            "GET",
            f"/search/issues?q=is%3Apr+is%3Aopen+author%3A{OWNER}&per_page=100",
            {"total_count": 1, "items": [{}], "incomplete_results": False},
        )
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})
        listing = GitHubCodeHost(token=TOKEN).intake_request_listing

        with api.serving(), patch.object(host, "intake_request_listing", create=True, side_effect=listing):
            assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.URL_A).exists()

    def test_partial_author_listings_defer_an_unmatched_claim_until_the_next_complete_read(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER), _issue(self.URL_B, author=OWNER)]})
        scanner = self._scanner(host, identities=TRUSTED)
        merged: list[RawAPIDict] = [{"html_url": "https://github.com/souliane/teatree/pull/7", "body": "Closes #100"}]

        def list_merged(*, author: str) -> list[RawAPIDict]:
            if author == COLLEAGUE:
                raise TimeoutError
            return merged

        with patch.object(host, "list_my_merged_prs", side_effect=list_merged):
            assert scanner.scan() == []
            assert not ImplementedIssueMarker.objects.filter(overlay=self.OVERLAY).exists()
        host.related[self.URL_A] = [{"url": merged[0]["html_url"], "state": "merged", "closes": True}]
        host.merged_prs = merged
        assert [signal.payload["url"] for signal in scanner.scan()] == [self.URL_B]

    def test_the_first_omitted_merged_request_is_resolved_for_each_unmatched_issue(self) -> None:
        for forge in ("gitlab", "github"):
            with self.subTest(forge=forge):
                base = f"https://{forge}.com/team/work"
                issues = base + ("/-/issues/" if forge == "gitlab" else "/issues/")
                pulls = base + ("/-/merge_requests/" if forge == "gitlab" else "/pull/")
                retained = [{"web_url": pulls + str(i), "body": "routine change"} for i in range(1, 101)]
                if forge == "github":
                    api = FakeGitHub()
                    api.answer(
                        "GET",
                        "/search/issues?q=is%3Apr+is%3Amerged+author%3Asouliane&per_page=100",
                        {"total_count": 101, "items": retained},
                    )
                    with api.serving():
                        listed = GitHubCodeHost(token=TOKEN).intake_request_listing(author=OWNER, merged=True)
                else:
                    with patch.object(GitLabAPI, "get_json", return_value=retained):
                        listed = GitLabAPI(token="test").intake_request_listing(author=OWNER, merged=True)
                covered, clean = issues + "310", issues + "311"
                host = _Host(
                    authored={OWNER: [_issue(covered, author=OWNER), _issue(clean, author=OWNER)]},
                    merged_prs=listed.rows,
                    related={
                        covered: [{"url": pulls + "101", "state": "merged", "closes": True, "author": OWNER}],
                        clean: [],
                    },
                )
                with patch.object(
                    host,
                    "intake_request_listing",
                    create=True,
                    side_effect=lambda *, author, merged, listed=listed: listed if merged else ForgeListing([]),
                ):
                    assert [signal.payload["url"] for signal in self._scanner(host).scan()] == [clean]

    def test_a_release_branch_merge_keeps_the_issue_claimable(self) -> None:
        url = "https://github.com/souliane/teatree/pull/7"
        host = _Host(
            authored={OWNER: [_issue(self.URL_A, author=OWNER)]},
            merged_prs=[{"html_url": url, "body": "Closes #100"}],
            related={self.URL_A: [{"url": url, "closes": False, "state": "merged", "target_branch": "release"}]},
        )
        assert [signal.payload["url"] for signal in self._scanner(host).scan()] == [self.URL_A]

    def test_claims_when_forge_is_clean(self) -> None:
        host = _Host(
            authored={OWNER: [_issue(self.URL_A, author=OWNER)]},
            open_prs=[{"html_url": "https://github.com/souliane/teatree/pull/7", "head": {"ref": "999-unrelated"}}],
        )

        signals = self._scanner(host).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_A]
        assert ImplementedIssueMarker.objects.filter(issue_url=self.URL_A, overlay=self.OVERLAY).exists()

    def test_disabled_readback_claims_without_forge_query(self) -> None:
        host = _Host(
            authored={OWNER: [_issue(self.URL_A, author=OWNER)]},
            open_prs=[{"html_url": "https://github.com/souliane/teatree/pull/7", "head": {"ref": "100-feature-x"}}],
        )

        signals = self._scanner(host, readback_enabled=False).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_A]


class IssueIntakeRepoScopeTests(_PublicRepoTestCase):
    """Repo-scoped intake — app handles skipped, cross-repo issues refused (the firehose fix).

    Two failures the pre-fix scanner had: (1) it queried EVERY trusted handle,
    including the ``app/github-actions`` CI-bot row, whose ``author:`` search
    returns a 1000-result firehose of bot issues from all of GitHub; (2) it never
    scoped the query to the overlay's own repos, so a trusted human's issue filed
    on SOMEONE ELSE's public repo passed the author gate and got claimed — a
    cross-repo safety hole, not just noise.
    """

    OVERLAY_REPO = "souliane/teatree"
    FOREIGN_URL = "https://github.com/stranger/other-repo/issues/7"

    def test_repo_slugs_are_plumbed_into_every_query(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        self._scanner(host, repo_slugs=(self.OVERLAY_REPO,)).scan()

        assert host.queried_repo_slugs
        assert all(slugs == (self.OVERLAY_REPO,) for slugs in host.queried_repo_slugs)

    def test_trusted_author_issue_on_foreign_repo_is_not_claimed(self) -> None:
        """The cross-repo SAFETY pin: an owner issue on someone else's repo is never claimed."""
        host = _Host(authored={OWNER: [_issue(self.FOREIGN_URL, author=OWNER)]})

        signals = self._scanner(host, repo_slugs=(self.OVERLAY_REPO,)).scan()

        assert signals == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=self.FOREIGN_URL).exists()

    def test_trusted_author_issue_on_own_repo_is_still_claimed(self) -> None:
        """Regression: an owner issue on the overlay's OWN repo is claimed as before."""
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        signals = self._scanner(host, repo_slugs=(self.OVERLAY_REPO,)).scan()

        assert [s.payload["url"] for s in signals] == [self.URL_A]
        assert ImplementedIssueMarker.objects.filter(issue_url=self.URL_A, overlay=self.OVERLAY).exists()


def _assigned(issue: RawAPIDict, assignee: str) -> RawAPIDict:
    return {**issue, "assignees": [{"login": assignee}]}


class IssueIntakeExistingWorkTests(_PublicRepoTestCase):
    """The work-exists rule: a ticket already owning the URL blocks a second intake.

    Ownership is every state but IGNORED. ``_handle_orchestrator`` reuses the
    existing row (``get_or_create(issue_url=...)``) and returns early for anything
    past NOT_STARTED, so a re-admission cannot schedule work — it only claims an
    ``ImplementedIssueMarker``, holds an intake budget slot until the dead grace
    abandons it, and re-admits on the next tick, forever.
    """

    def _ticket_at(self, state: str) -> None:
        Ticket.objects.create(issue_url=self.URL_A, overlay=self.OVERLAY, role=Ticket.Role.AUTHOR, state=state)

    def test_active_ticket_for_the_url_is_ignored(self) -> None:
        self._ticket_at(Ticket.State.NOT_STARTED)
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_a_planned_ticket_blocks_re_admission(self) -> None:
        self._ticket_at(Ticket.State.PLAN_RECORDED)
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_a_delivered_ticket_blocks_re_admission(self) -> None:
        self._ticket_at(Ticket.State.DELIVERED)
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        assert self._scanner(host).scan() == []
        assert not ImplementedIssueMarker.objects.exists()

    def test_an_ignored_ticket_leaves_the_issue_re_claimable(self) -> None:
        # The release valve: IGNORED is how an abandoned or dead ticket hands its
        # issue back, so the fix above cannot wedge an issue permanently.
        self._ticket_at(Ticket.State.IGNORED)
        host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})

        assert len(self._scanner(host).scan()) == 1

    def test_every_state_but_ignored_blocks_re_admission(self) -> None:
        blocking = []
        for state in Ticket.State.values:
            Ticket.objects.all().delete()
            ImplementedIssueMarker.objects.all().delete()
            self._ticket_at(state)
            host = _Host(authored={OWNER: [_issue(self.URL_A, author=OWNER)]})
            if self._scanner(host).scan() == []:
                blocking.append(state)

        assert set(blocking) == set(Ticket.State.values) - {Ticket.State.IGNORED}


class IssueIntakeStarvationVisibilityTests(_PublicRepoTestCase):
    """Every admissible candidate the budget passed over is recorded, not silently skipped."""

    OLD = "https://github.com/souliane/teatree/issues/4188"
    NEW = "https://github.com/souliane/teatree/issues/4234"

    def test_a_full_budget_records_every_passed_over_candidate(self) -> None:
        ImplementedIssueMarker.objects.claim("https://github.com/souliane/teatree/issues/1", overlay=self.OVERLAY)
        host = _Host(
            authored={
                OWNER: [
                    _issue(self.OLD, author=OWNER, created_at="2026-08-01T09:00:00Z"),
                    _issue(self.NEW, author=OWNER, created_at="2026-08-04T09:00:00Z"),
                ],
            },
        )

        assert self._scanner(host, max_concurrent=1).scan() == []

        waiting = UnclaimedIntakeCandidate.objects.filter(overlay=self.OVERLAY)
        assert sorted(waiting.values_list("issue_url", flat=True)) == sorted([self.OLD, self.NEW])
        assert waiting.get(issue_url=self.OLD).issue_created_at == dt.datetime(2026, 8, 1, 9, tzinfo=dt.UTC)

    def test_an_unclaimable_tick_still_records_the_queue_it_cannot_act_on(self) -> None:
        """A tick with ``can_claim=False`` must still witness."""
        host = _Host(authored={OWNER: [_issue(self.OLD, author=OWNER, created_at="2026-08-01T09:00:00Z")]})

        assert self._scanner(host, can_claim=False).scan() == []

        assert list(UnclaimedIntakeCandidate.objects.values_list("issue_url", flat=True)) == [self.OLD]

    def test_a_claimed_candidate_leaves_the_waiting_ledger(self) -> None:
        host = _Host(authored={OWNER: [_issue(self.OLD, author=OWNER, created_at="2026-08-01T09:00:00Z")]})
        UnclaimedIntakeCandidate.objects.sync(self.OVERLAY, [WaitingCandidate(issue_url=self.OLD)])

        assert len(self._scanner(host, max_concurrent=1).scan()) == 1

        assert not UnclaimedIntakeCandidate.objects.exists()

    def test_a_claim_refused_by_an_existing_holder_is_not_reported_as_starved(self) -> None:
        """A refused claim means somebody holds the issue — that is not a passed-over candidate."""
        self.fleet.held.add(self.OLD)
        host = _Host(authored={OWNER: [_issue(self.OLD, author=OWNER, created_at="2026-08-01T09:00:00Z")]})

        assert self._scanner(host, max_concurrent=0).scan() == []

        assert not UnclaimedIntakeCandidate.objects.exists()
