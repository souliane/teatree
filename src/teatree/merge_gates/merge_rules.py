"""The typed rules a repository's merge must meet before the factory merges it on its own.

A repository declares them as ``merge_rules`` in its ``repos`` row entry; one that declares none meets the default
three (a confirmed channel that is not a partner's, its declared default branch, an approved ticket with no
blocker). An unknown kind, an unknown key, an empty required value or an empty rule list holds the merge.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Protocol

import httpx

from teatree.core.gates.merge_guard import MergeGuard
from teatree.merge_gates.merge_guard_data import MergeContext
from teatree.seam_default.repos import declared_repos
from teatree.utils.url_slug import pr_ref_from_url


class MergeRuleKind(StrEnum):
    CHANNEL_NOT_IN = "channel_not_in"
    TARGET_IS_DEFAULT_BRANCH = "target_is_default_branch"
    APPROVAL_COUNT = "approval_count"
    LABEL_PRESENT = "label_present"
    E2E_RECEIPT_REQUIRED = "e2e_receipt_required"
    NO_UNANSWERED_BOT_DISCUSSION = "no_unanswered_bot_discussion"
    TITLE_MATCHES_FOR_PATHS = "title_matches_for_paths"
    TICKET_STATE = "ticket_state"


REQUIRED_VALUES: Mapping[MergeRuleKind, tuple[str, ...]] = MappingProxyType(
    {
        MergeRuleKind.CHANNEL_NOT_IN: ("channels",),
        MergeRuleKind.TARGET_IS_DEFAULT_BRANCH: (),
        MergeRuleKind.APPROVAL_COUNT: ("minimum",),
        MergeRuleKind.LABEL_PRESENT: ("labels",),
        MergeRuleKind.E2E_RECEIPT_REQUIRED: (),
        MergeRuleKind.NO_UNANSWERED_BOT_DISCUSSION: ("bots",),
        MergeRuleKind.TITLE_MATCHES_FOR_PATHS: ("paths", "title"),
        MergeRuleKind.TICKET_STATE: (),
    }
)


class MergeRuleError(ValueError):
    """A declared merge rule no gate can apply; the message names the rule and why."""


class MergeRuleReads(Protocol):
    def unanswered_openers(self, mr_url: str, bots: frozenset[str]) -> frozenset[str]: ...

    def changed_paths(self, mr_url: str) -> list[str]: ...

    def e2e_refusal(self, ctx: MergeContext) -> str: ...


@dataclass(frozen=True, slots=True)
class MergeRule:
    kind: MergeRuleKind
    channels: tuple[str, ...] = ()
    minimum: int = 0
    labels: tuple[str, ...] = ()
    bots: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    title: str = ""

    @classmethod
    def parse(cls, table: Mapping[str, object]) -> "MergeRule":
        try:
            kind = MergeRuleKind(str(table.get("kind")))
        except ValueError as unknown:
            msg = f"unknown rule kind {table.get('kind')!r}"
            raise MergeRuleError(msg) from unknown
        required = REQUIRED_VALUES[kind]
        if extra := sorted(set(table) - {"kind", *required}):
            msg = f"{kind} takes no {', '.join(extra)}"
            raise MergeRuleError(msg)
        values = {key: _required_value(kind, key, table.get(key)) for key in required}
        return cls(kind, **values)

    def channel_refusal(self, ctx: MergeContext, _reads: MergeRuleReads) -> MergeGuard | None:
        if not ctx.channel_name.strip():
            return _held("channel name could not be confirmed — auto-merge requires a known-safe channel")
        if ctx.channel_name in self.channels:
            return _held(f"partner channel '{ctx.channel_name}' — auto-merge is never performed here")
        return None

    @staticmethod
    def target_refusal(ctx: MergeContext, _reads: MergeRuleReads) -> MergeGuard | None:
        default_branch = declared_repos().default_branches.get(ctx.repo_name, "main")
        if ctx.target_branch != default_branch:
            return _held(f"target branch '{ctx.target_branch}' is not the default '{default_branch}'")
        return None

    def approval_refusal(self, ctx: MergeContext, _reads: MergeRuleReads) -> MergeGuard | None:
        if ctx.approver_count < self.minimum:
            return _waits(f"{ctx.approver_count} approval(s), the repository requires {self.minimum}")
        return None

    def label_refusal(self, ctx: MergeContext, _reads: MergeRuleReads) -> MergeGuard | None:
        missing = [label for label in self.labels if label not in ctx.labels]
        return _waits(f"label(s) missing: {', '.join(missing)}") if missing else None

    @staticmethod
    def e2e_refusal(ctx: MergeContext, reads: MergeRuleReads) -> MergeGuard | None:
        reason = reads.e2e_refusal(ctx)
        return _waits(reason) if reason else None

    def bot_discussion_refusal(self, ctx: MergeContext, reads: MergeRuleReads) -> MergeGuard | None:
        waiting = sorted(reads.unanswered_openers(ctx.mr_url, frozenset(bot.casefold() for bot in self.bots)))
        return _waits(f"a discussion {', '.join(waiting)} opened is unanswered") if waiting else None

    def title_refusal(self, ctx: MergeContext, reads: MergeRuleReads) -> MergeGuard | None:
        touched = _first_match(reads.changed_paths(ctx.mr_url), self.paths)
        if touched and not re.search(self.title, ctx.mr_title):
            return _waits(f"the change touches {touched}, so its title must match {self.title!r}")
        return None

    @staticmethod
    def ticket_refusal(ctx: MergeContext, _reads: MergeRuleReads) -> MergeGuard | None:
        if ctx.has_blockers:
            return _waits("ticket has open blockers")
        if ctx.ticket_review_state != "approved":
            return _waits(f"ticket review state is '{ctx.ticket_review_state}', expected 'approved'")
        return None


type _Judge = Callable[[MergeRule, MergeContext, MergeRuleReads], MergeGuard | None]

_JUDGES: Mapping[MergeRuleKind, _Judge] = MappingProxyType(
    {
        MergeRuleKind.CHANNEL_NOT_IN: MergeRule.channel_refusal,
        MergeRuleKind.TARGET_IS_DEFAULT_BRANCH: lambda _rule, ctx, reads: MergeRule.target_refusal(ctx, reads),
        MergeRuleKind.APPROVAL_COUNT: MergeRule.approval_refusal,
        MergeRuleKind.LABEL_PRESENT: MergeRule.label_refusal,
        MergeRuleKind.E2E_RECEIPT_REQUIRED: lambda _rule, ctx, reads: MergeRule.e2e_refusal(ctx, reads),
        MergeRuleKind.NO_UNANSWERED_BOT_DISCUSSION: MergeRule.bot_discussion_refusal,
        MergeRuleKind.TITLE_MATCHES_FOR_PATHS: MergeRule.title_refusal,
        MergeRuleKind.TICKET_STATE: lambda _rule, ctx, reads: MergeRule.ticket_refusal(ctx, reads),
    }
)


def judge_merge(
    ctx: MergeContext, *, partner_channels: Sequence[str], reads: MergeRuleReads, in_thread: bool
) -> MergeGuard:
    """The first of the repository's rules that holds the merge, in declared order; allowed when none does."""
    try:
        rules = repository_rules(ctx.mr_url, partner_channels=partner_channels)
    except ValueError as unusable:
        return _held(f"the merge rules of {ctx.mr_url} cannot be applied: {unusable}")
    for rule in rules:
        if rule.kind is MergeRuleKind.CHANNEL_NOT_IN and not in_thread:
            continue
        try:
            guard = _JUDGES[rule.kind](rule, ctx, reads)
        except (RuntimeError, ValueError, httpx.HTTPError) as unread:
            return _held(f"{rule.kind} could not be read ({type(unread).__name__}): {unread}")
        if guard is not None:
            return guard
    return MergeGuard.allow()


def repository_rules(mr_url: str, *, partner_channels: Sequence[str]) -> tuple[MergeRule, ...]:
    ref = pr_ref_from_url(mr_url)
    declared = None if ref is None else declared_repos().merge_rules_for(ref.slug)
    if declared is None:
        return (
            MergeRule(MergeRuleKind.CHANNEL_NOT_IN, channels=tuple(partner_channels)),
            MergeRule(MergeRuleKind.TARGET_IS_DEFAULT_BRANCH),
            MergeRule(MergeRuleKind.TICKET_STATE),
        )
    if not declared:
        msg = "merge_rules is an empty list, so nothing says the merge is safe"
        raise MergeRuleError(msg)
    return tuple(MergeRule.parse(table) for table in declared)


def _required_value(kind: MergeRuleKind, key: str, value: object) -> object:
    if key == "minimum":
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        msg = f"{kind} needs minimum, a positive number"
        raise MergeRuleError(msg)
    if key == "title":
        if isinstance(value, str) and value.strip():
            try:
                re.compile(value)
            except re.error as invalid:
                msg = f"{kind} title {value!r} is not a pattern"
                raise MergeRuleError(msg) from invalid
            return value
        msg = f"{kind} needs title, a non-empty pattern"
        raise MergeRuleError(msg)
    if isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
        return tuple(item.strip() for item in value)
    msg = f"{kind} needs {key}, a non-empty list of texts"
    raise MergeRuleError(msg)


def _first_match(paths: Iterable[str], globs: Sequence[str]) -> str:
    return next((path for path in paths if any(PurePosixPath(path).full_match(glob) for glob in globs)), "")


def _held(reason: str) -> MergeGuard:
    return MergeGuard(allowed=False, escalate=True, reason=reason)


def _waits(reason: str) -> MergeGuard:
    return MergeGuard(allowed=False, escalate=False, reason=reason)
