"""A repository's declared merge rules decide the factory's own merge, through the overlay's merge guard."""

from dataclasses import dataclass, field, replace

import httpx
import pytest

from teatree.merge_gates.merge_guard_data import MergeContext, MergeDataProvider
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import declaring, entry

PROJECT = "example-group/merge-rules-product"
URL = f"https://gitlab.com/{PROJECT}/-/merge_requests/41"
CLEAN = MergeContext(
    mr_title="fix(core): keep the login redirect",
    mr_description="",
    target_branch="main",
    repo_name="merge-rules-product",
    ticket_review_state="approved",
    channel_name="review-team",
    mr_url=URL,
    mr_iid="41",
    has_blockers=False,
    head_sha="a" * 40,
    labels=("ready",),
    approver_count=2,
)


@dataclass
class _Reads:
    openers: frozenset[str] = frozenset()
    paths: list[str] = field(default_factory=lambda: ["src/app/views.py"])
    e2e: str = ""
    failure: Exception | None = None

    def unanswered_openers(self, mr_url: str, bots: frozenset[str]) -> frozenset[str]:
        assert mr_url == URL
        return self._read(self.openers & bots)

    def changed_paths(self, mr_url: str) -> list[str]:
        assert mr_url == URL
        return self._read(self.paths)

    def e2e_refusal(self, ctx: MergeContext) -> str:
        assert ctx.head_sha == CLEAN.head_sha
        return self._read(self.e2e)

    def _read[T](self, value: T) -> T:
        if self.failure is not None:
            raise self.failure
        return value


def _guard(
    rules: list[dict[str, object]] | None,
    ctx: MergeContext = CLEAN,
    reads: _Reads | None = None,
    *,
    in_thread: bool = True,
) -> tuple[bool, bool, str]:
    class _Provider(MergeDataProvider):
        def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
            return ctx

    overlay = DefaultOverlay()
    overlay._merge_data_provider = _Provider()
    overlay._merge_rule_reads = reads or _Reads()
    overlay.config.partner_channels = ["a-partner-channel"]
    declared = {} if rules is None else {"merge_rules": rules}
    with declaring([entry("merge-rules-product", PROJECT, **declared)]):
        guard = (
            overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts1")
            if in_thread
            else overlay.loop_merge_guard(URL)
        )
    return guard.allowed, guard.escalate, guard.reason


@pytest.mark.parametrize(
    ("rule", "ctx", "reads", "allowed"),
    [
        ({"kind": "channel_not_in", "channels": ["a-partner-channel"]}, CLEAN, None, True),
        (
            {"kind": "channel_not_in", "channels": ["a-partner-channel"]},
            replace(CLEAN, channel_name="a-partner-channel"),
            None,
            False,
        ),
        ({"kind": "target_is_default_branch"}, CLEAN, None, True),
        ({"kind": "target_is_default_branch"}, replace(CLEAN, target_branch="release"), None, False),
        ({"kind": "approval_count", "minimum": 2}, CLEAN, None, True),
        ({"kind": "approval_count", "minimum": 3}, CLEAN, None, False),
        ({"kind": "label_present", "labels": ["ready"]}, CLEAN, None, True),
        ({"kind": "label_present", "labels": ["ready", "qa-passed"]}, CLEAN, None, False),
        ({"kind": "e2e_receipt_required"}, CLEAN, _Reads(), True),
        ({"kind": "e2e_receipt_required"}, CLEAN, _Reads(e2e="no posted e2e run at a1b2c3d4"), False),
        ({"kind": "no_unanswered_bot_discussion", "bots": ["review-bot"]}, CLEAN, _Reads(), True),
        (
            {"kind": "no_unanswered_bot_discussion", "bots": ["Review-Bot"]},
            CLEAN,
            _Reads(openers=frozenset({"review-bot"})),
            False,
        ),
        (
            {"kind": "title_matches_for_paths", "paths": ["migrations/**"], "title": r"\[migration\]"},
            CLEAN,
            _Reads(paths=["src/app/views.py"]),
            True,
        ),
        (
            {"kind": "title_matches_for_paths", "paths": ["migrations/**"], "title": r"\[migration\]"},
            CLEAN,
            _Reads(paths=["migrations/0042_add_rate.py"]),
            False,
        ),
        ({"kind": "ticket_state"}, CLEAN, None, True),
        ({"kind": "ticket_state"}, replace(CLEAN, has_blockers=True), None, False),
    ],
    ids=[
        "channel-allows",
        "channel-holds",
        "target-allows",
        "target-holds",
        "approvals-allow",
        "approvals-hold",
        "labels-allow",
        "labels-hold",
        "e2e-allows",
        "e2e-holds",
        "bot-discussion-allows",
        "bot-discussion-holds",
        "title-allows",
        "title-holds",
        "ticket-allows",
        "ticket-holds",
    ],
)
def test_each_rule_kind_allows_a_clean_merge_and_holds_the_one_it_names(
    rule: dict[str, object], ctx: MergeContext, reads: _Reads | None, *, allowed: bool
) -> None:
    assert _guard([rule], ctx, reads)[0] is allowed


class TestDeclaredRulesFailClosed:
    @pytest.mark.parametrize(
        "rules",
        [
            [],
            [{"kind": "merge_when_green"}],
            [{"kind": "label_present", "labels": []}],
            [{"kind": "approval_count", "minimum": 0}],
            [{"kind": "target_is_default_branch", "branch": "main"}],
            [{"kind": "title_matches_for_paths", "paths": ["a/**"], "title": "("}],
        ],
        ids=["no-rule", "unknown-kind", "empty-required-list", "no-approval", "unknown-key", "broken-pattern"],
    )
    def test_a_rule_list_that_cannot_be_applied_holds_and_escalates(self, rules: list[dict[str, object]]) -> None:
        allowed, escalate, reason = _guard(rules)

        assert (allowed, escalate) == (False, True)
        assert "cannot be applied" in reason

    def test_a_read_a_rule_needs_that_fails_holds_and_escalates(self) -> None:
        reads = _Reads(failure=httpx.ConnectError("forge down"))

        assert _guard([{"kind": "e2e_receipt_required"}], reads=reads)[:2] == (False, True)

    def test_declared_rules_replace_the_default_three(self) -> None:
        unapproved = replace(CLEAN, ticket_review_state="pending", target_branch="release")

        assert _guard([{"kind": "approval_count", "minimum": 1}], unapproved)[0] is True
        assert _guard(None, unapproved)[0] is False


def test_the_loop_merge_judges_every_rule_but_the_channel() -> None:
    partner = replace(CLEAN, channel_name="a-partner-channel")
    rules: list[dict[str, object]] = [
        {"kind": "channel_not_in", "channels": ["a-partner-channel"]},
        {"kind": "label_present", "labels": ["ready"]},
    ]

    assert _guard(rules, partner, in_thread=False)[0] is True
    assert _guard(rules, replace(partner, labels=()), in_thread=False)[0] is False
