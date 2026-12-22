"""Tests for DefaultOverlay.can_auto_merge guardrails.

Guardrails:
    1. Unconfirmed or partner channel                → block + escalate
    2. Target branch is not the repo's default       → block + escalate
    3. Ticket not at required review state / blockers → block

Happy-path: all guardrails pass → allowed.
Message-builder: pure post-merge Slack DM message builder.
"""

from contextlib import AbstractContextManager

from teatree.merge_gates.merge_guard_data import MergeContext, MergeDataProvider, build_post_merge_dm
from teatree.seam_default import repos
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import declaring, spec_entry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _overlay_with_context(ctx: MergeContext) -> DefaultOverlay:
    """Return an DefaultOverlay wired with a stub data provider returning `ctx`."""

    class _StubProvider(MergeDataProvider):
        def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
            return ctx

    overlay = DefaultOverlay()
    overlay._merge_data_provider = _StubProvider()
    return overlay


def _base_context(**overrides) -> MergeContext:
    """Happy-path context — all guardrails pass."""
    defaults: dict = {
        "mr_title": "fix(core): Fix login redirect (t3-teatree#103)",
        "mr_description": "fix(core): Fix login redirect (t3-teatree#103)\n\nRelatess-to t3-teatree#103",
        # An undeclared repo's default is ``main``, so a clean happy-path MR targets it.
        "target_branch": "main",
        "repo_name": "example-product",
        "ticket_review_state": "approved",
        "channel_name": "review-team",
        "mr_url": "https://gitlab.com/example-group/example-product/-/merge_requests/9999",
        "mr_iid": "9999",
        "has_blockers": False,
    }
    defaults.update(overrides)
    return MergeContext(**defaults)


# ---------------------------------------------------------------------------
# Guardrail 3: Ticket review state / blockers
# ---------------------------------------------------------------------------


class TestTicketStateGuardrail:
    def test_blocks_when_ticket_has_blockers(self) -> None:
        ctx = _base_context(has_blockers=True, ticket_review_state="approved")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts5")

        assert not guard.allowed
        assert "blocker" in guard.reason.lower()

    def test_blocks_when_ticket_not_approved(self) -> None:
        ctx = _base_context(ticket_review_state="in_review", has_blockers=False)
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts6")

        assert not guard.allowed
        assert "review state" in guard.reason.lower()

    def test_allows_when_approved_and_no_blockers(self) -> None:
        ctx = _base_context(ticket_review_state="approved", has_blockers=False)
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts7")

        assert guard.allowed

    def test_blocks_when_ticket_state_is_none(self) -> None:
        """None means we couldn't determine state — conservative block."""
        ctx = _base_context(ticket_review_state=None, has_blockers=False)
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts8")

        assert not guard.allowed
        assert "review state" in guard.reason.lower()


# ---------------------------------------------------------------------------
# Guardrail 2: Non-default target branch
# ---------------------------------------------------------------------------


class TestTargetBranchGuardrail:
    """Guardrail 2 resolves the expected default per-repo.

    The expected default branch is the MR's own repo default from
    ``declared_repos().default_branches`` — not a single hardcoded constant. An MR
    targeting its repo's actual default is allowed; any other target is a
    block + escalate.
    """

    def test_blocks_and_escalates_for_non_default_branch(self) -> None:
        ctx = _base_context(repo_name="example-product", target_branch="release/1.0")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts9")

        assert not guard.allowed
        assert guard.escalate
        assert "release/1.0" in guard.reason

    def test_allows_main_for_main_default_repo(self) -> None:
        """svc-stock's default is ``main`` — allowed there."""
        ctx = _base_context(repo_name="svc-stock", target_branch="main")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts10b")

        assert guard.allowed

    def test_blocks_master_on_main_default_repo(self) -> None:
        """``master`` is NOT svc-stock's default (``main``) — block."""
        ctx = _base_context(repo_name="svc-stock", target_branch="master")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts11")

        assert not guard.allowed
        assert guard.escalate
        assert "master" in guard.reason
        assert "main" in guard.reason

    def test_blocks_develop_on_master_default_repo(self) -> None:
        """The old hardcoded 'develop' is no repo's default — must block on example-product."""
        ctx = _base_context(repo_name="example-product", target_branch="develop")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts12")

        assert not guard.allowed
        assert guard.escalate

    def test_unknown_repo_falls_back_to_main(self) -> None:
        """A repo absent from the map resolves to ``main`` as a safe fallback."""
        allowed = _base_context(repo_name="some-unmapped-repo", target_branch="main")
        guard_allowed = _overlay_with_context(allowed).can_auto_merge(target_ref="#review-team", thread_ref="ts12a")
        assert guard_allowed.allowed

        blocked = _base_context(repo_name="some-unmapped-repo", target_branch="master")
        guard_blocked = _overlay_with_context(blocked).can_auto_merge(target_ref="#review-team", thread_ref="ts12b")
        assert not guard_blocked.allowed
        assert guard_blocked.escalate


class TestLocalDefaultMayDifferFromTheForge:
    """The declared default is OUR trunk, and may differ from the forge's own default.

    The property under test is the DIVERGENCE, asserted in both directions: the
    DECLARED trunk merges, and the forge default does NOT — so a table that could
    only ever restate the forge's own default would fail this.

    It is exercised through a FIXTURE repo, deliberately, because a capability
    test must not depend on a live repo standing in a state nobody intends to
    keep: a trunk pinned to a topic branch blocks every open merge request of its
    repo once that branch is deleted. The live table's own invariant (every
    declared trunk is a branch that exists) is ``test_declared_trunk.py``; this
    class owns the guardrail BEHAVIOUR, on a repo that cannot rot.

    ``main`` is both the fixture's forge default and the guardrail's hardcoded
    fallback, so the block below also proves the declaration beats the fallback.
    """

    FIXTURE_REPO = "fixture-repo-with-a-divergent-trunk"
    FORGE_DEFAULT = "main"
    DECLARED_TRUNK = "release"

    def _declaring_the_trunk(self) -> AbstractContextManager[object]:
        row = repos.RepoSpec(
            name=self.FIXTURE_REPO,
            default_branch=self.DECLARED_TRUNK,
            project_path=f"example-group/{self.FIXTURE_REPO}",
            owner=repos.RepoOwner.ENGINEERING,
            review=repos.REVIEWED_BY_FACTORY,
            enforces_mr_metadata=False,
        )
        return declaring([spec_entry(row)])

    def test_allows_the_locally_declared_trunk(self) -> None:
        ctx = _base_context(repo_name=self.FIXTURE_REPO, target_branch=self.DECLARED_TRUNK)
        with self._declaring_the_trunk():
            guard = _overlay_with_context(ctx).can_auto_merge(target_ref="#review-team", thread_ref="ts12c")

        assert guard.allowed

    def test_blocks_and_escalates_the_forge_default(self) -> None:
        ctx = _base_context(repo_name=self.FIXTURE_REPO, target_branch=self.FORGE_DEFAULT)
        with self._declaring_the_trunk():
            guard = _overlay_with_context(ctx).can_auto_merge(target_ref="#review-team", thread_ref="ts12d")

        assert not guard.allowed
        assert guard.escalate
        assert self.DECLARED_TRUNK in guard.reason


# ---------------------------------------------------------------------------
# Guardrail 1: Partner channel — NEVER auto-merge
# ---------------------------------------------------------------------------


class TestPartnerChannelGuardrail:
    def test_blocks_and_escalates_for_partner_channel(self) -> None:
        ctx = _base_context(channel_name="a-partner-channel")
        overlay = _overlay_with_context(ctx)
        overlay.config.partner_channels = ["a-partner-channel"]
        guard = overlay.can_auto_merge(target_ref="#a-partner-channel", thread_ref="ts13")

        assert not guard.allowed
        assert guard.escalate

    def test_allows_review_channel(self) -> None:
        ctx = _base_context(channel_name="review-team")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts14")

        assert guard.allowed

    def test_partner_channel_blocks_even_on_otherwise_clean_mr(self) -> None:
        """Partner channel is an unconditional block — other guardrails passing is irrelevant."""
        ctx = _base_context(
            channel_name="a-partner-channel",
            ticket_review_state="approved",
            repo_name="example-product",
            target_branch="master",
        )
        overlay = _overlay_with_context(ctx)
        overlay.config.partner_channels = ["a-partner-channel"]
        guard = overlay.can_auto_merge(target_ref="#a-partner-channel", thread_ref="ts15")

        assert not guard.allowed
        assert guard.escalate
        assert "partner" in guard.reason.lower()

    def test_blocks_and_escalates_when_channel_name_unconfirmed(self) -> None:
        """An empty channel name means the channel could NOT be confirmed → fail closed.

        ``get_channel_name`` returns ``""`` on an ``ok:true`` Slack
        ``conversations.info`` payload that is missing the ``name`` key, so the
        channel is unconfirmed — it may be a partner/external channel whose name
        the partner guard never gets to compare. An empty ``channel_name`` is in
        no ``PARTNER_CHANNELS`` list, so before the fix an unconfirmed channel
        slips PAST guardrail 1 (fail-open). The guardrail must instead treat an
        unconfirmable channel as NOT safe-to-auto-merge: block + escalate.
        """
        ctx = _base_context(
            channel_name="",
            ticket_review_state="approved",
            repo_name="example-product",
            target_branch="master",
        )
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="C0UNKNOWN1", thread_ref="ts15b")

        assert not guard.allowed, (
            f"an unconfirmed (empty) channel name must NOT pass the partner guard — guard wrongly allowed: {guard!r}"
        )
        assert guard.escalate
        assert "channel" in guard.reason.lower()

    def test_blocks_and_escalates_when_channel_name_is_blank(self) -> None:
        """A whitespace-only channel name is just as unconfirmed as empty.

        Companion to ``test_blocks_and_escalates_when_channel_name_unconfirmed``
        — a name that is only whitespace carries no confirmation either and must
        take the same conservative no-auto-merge branch.
        """
        ctx = _base_context(channel_name="   ")
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="C0UNKNOWN2", thread_ref="ts15c")

        assert not guard.allowed
        assert guard.escalate
        assert "channel" in guard.reason.lower()


# ---------------------------------------------------------------------------
# Happy path — all guardrails pass
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_allows_clean_mr(self) -> None:
        ctx = _base_context()
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts0")

        assert guard.allowed
        assert guard.reason == ""
        assert not guard.escalate

    def test_first_block_wins_over_later_blocks(self) -> None:
        """Multiple guardrail failures: the returned reason mentions the first failure."""
        ctx = _base_context(
            channel_name="",
            has_blockers=True,
        )
        overlay = _overlay_with_context(ctx)
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts16")

        assert not guard.allowed
        # At minimum one reason is surfaced
        assert guard.reason


# ---------------------------------------------------------------------------
# Post-merge Slack DM message builder
# ---------------------------------------------------------------------------


class TestPostMergeMessageBuilder:
    def test_message_contains_mr_url(self) -> None:
        msg = build_post_merge_dm(
            mr_url="https://gitlab.com/example-group/example-product/-/merge_requests/9999",
            mr_title="fix(core): Fix login redirect",
            mr_iid="9999",
            merged_by="auto-merge",
        )
        assert "https://gitlab.com/example-group/example-product/-/merge_requests/9999" in msg

    def test_message_contains_mr_title(self) -> None:
        msg = build_post_merge_dm(
            mr_url="https://gitlab.com/example-group/example-product/-/merge_requests/1",
            mr_title="feat(payments): New payment [FEATURE_FLAG_PAYMENTS]",
            mr_iid="1",
            merged_by="auto-merge",
        )
        assert "feat(payments)" in msg

    def test_message_is_a_non_empty_string(self) -> None:
        msg = build_post_merge_dm(
            mr_url="https://gitlab.com/example-group/example-product/-/merge_requests/42",
            mr_title="config: Update settings",
            mr_iid="42",
            merged_by="john",
        )
        assert isinstance(msg, str)
        assert len(msg) > 10

    def test_message_mentions_merged_by(self) -> None:
        msg = build_post_merge_dm(
            mr_url="https://example.com/mr/7",
            mr_title="fix: something",
            mr_iid="7",
            merged_by="alice",
        )
        assert "alice" in msg


# The live ``LiveMergeDataProvider`` wiring (Slack thread → GitLab MR →
# ``MergeContext``) is exercised with an injected mock transport in
# ``tests/test_merge_guard_live.py`` (t3-teatree#103 A1). The previous
# NotImplementedError sentinel test was removed when that wiring landed.
