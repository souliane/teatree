"""A review of the loop's own pull request is dispatched at the head its checkout and the forge share.

The reviewer reads the checkout's diff while its verdict binds to the head stamped on the ticket, so a
branch pushed after the checkout was prepared yields a verdict about code nobody read. Before such a
review opens, this guard makes the checkout and the forge agree on one head and stamps it, or holds the
dispatch with a recorded reason. It moves a clean checkout that is provably behind, and reviews one provably ahead
at its own head without pushing it: the push of that head waits for the review to pass (``open_request_review``).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import partial
from hashlib import sha256
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from teatree.agents.usage_window import ParkOptions, record_park
from teatree.core.cleanup.process_table import read_process_table
from teatree.core.factory.stuck_ticket_halt import REPEATED_PARK_THRESHOLD, record_ticket_halt, ticket_halt_is_current
from teatree.core.gates.main_clone_env import is_managed_main_clone
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import REFUSING_CHECK_VERDICTS
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError, read_or_refuse
from teatree.core.modelkit.review_state import reviewed_head
from teatree.core.models import DeferredQuestion, Task, TaskAttempt, Worktree
from teatree.core.models.checkout_custody import Custody
from teatree.core.models.review_checkout import matches_review_origin, review_checkout
from teatree.core.models.review_target import own_pr_review_ref
from teatree.core.models.usage_window_state import REVIEW_HELD_PREFIX
from teatree.core.models.worktree_occupancy import task_holder_id
from teatree.core.review.live_head import live_head_at
from teatree.core.worktree.checkout_state import CheckoutState, checkout_state
from teatree.utils import git
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError, TimeoutExpired

logger = logging.getLogger(__name__)

_HOLD_RETRY = timedelta(minutes=30)
_FETCH_TIMEOUT_SECONDS = 120.0
_OPEN_STATES = frozenset({"OPEN", "OPENED"})
_SETTLED_STATES = frozenset({"MERGED", "CLOSED", "LOCKED"})
_QUESTION_MARKER_PREFIX = "review-hold:"
_GIT_FAILURES = (OSError, RuntimeError, ValueError, TimeoutExpired, CommandFailedError)


class HoldCause(StrEnum):
    FORGE_UNREADABLE = "the forge did not answer for"
    STATE_UNKNOWN = "the forge did not say whether the pull request is open"
    HEAD_UNREADABLE = "the forge did not name the pull request head"
    HEAD_MOVED = "the forge head moved during alignment"
    NO_CHECKOUT = "the ticket has no checkout on disk"
    MAIN_CLONE = "the ticket checkout is the runtime source clone"
    OTHER_ORIGIN = "the ticket's checkout has another origin:"
    WRONG_BRANCH = "the ticket's checkout is not on the ticket branch, it is on"
    UNCOMMITTED = "the ticket's checkout holds uncommitted work"
    UNPUSHED = "the ticket's checkout holds commits the pull request does not"
    FETCH_FAILED = "the pull request head could not be fetched:"
    FETCHED_OTHER = "the fetched head is not the head the forge named"
    NOT_COMPARABLE = "the checkout could not be compared with the forge head:"
    CHECKS = "the required checks at the forge head are"
    NO_PROCESS_EVIDENCE = "there is no live-process evidence for the checkout:"
    BUSY = "a live process is working in the checkout"
    CHANGED = "the ticket's checkout changed while its review was prepared"
    NOT_LANDED = "the ticket's checkout did not land on the forge head"
    NOT_STAMPED = "the ticket did not record the forge head"
    UNREADABLE_CHECKOUT = "the checkout could not be read:"


class _ReviewHeldError(Exception):
    """The review must not open yet; ``unsaved_state`` keys the owner's work when that is what blocks it."""

    def __init__(self, cause: HoldCause, detail: str = "", *, unsaved_state: str = "") -> None:
        super().__init__(f"{cause} {detail}".strip())
        self.unsaved_state = unsaved_state


def prepare_own_pr_review_head(task: Task, *, phase: str) -> TaskAttempt | None:
    """A parked attempt when *task*'s own-PR review must wait, else ``None``: the checkout is then at the forge head."""
    ref = own_pr_review_ref(task, phase)
    if ref is None:
        return None
    try:
        _OwnPrHead(task, ref).align()
    except _ReviewHeldError as held:
        return _record_hold(task, ref, held)
    return None


@dataclass(frozen=True, slots=True)
class _OwnPrHead:
    task: Task
    ref: PrRef

    def align(self) -> None:
        forge = self._read("the pull request", partial(CodeHostQuery.for_ref, self.ref))
        if self._settled(forge):
            return
        forge_head = self._forge_head()
        worktree = self._worktree()
        path = worktree.worktree_path
        before = self._state(path)
        local = self._git(path, "rev-parse", "--verify", "HEAD")
        if local != forge_head and before.branch != worktree.branch:
            raise _ReviewHeldError(HoldCause.WRONG_BRANCH, before.branch)
        if before.dirty:
            raise _ReviewHeldError(
                HoldCause.UNCOMMITTED, _at(forge_head), unsaved_state=f"{forge_head}:{before.digest}"
            )
        if local != forge_head:
            head, digest = self._advance(worktree, forge, forge_head, local, before)
        else:
            self._require_checks(forge)
            head, digest = forge_head, before.digest
        if self._forge_head() != forge_head:
            raise _ReviewHeldError(HoldCause.HEAD_MOVED)
        self._require_still_at(path, head, digest)
        self._stamp(head)

    def _stamp(self, head: str) -> None:
        ticket = self.task.ticket
        ticket.refresh_from_db(fields=["extra"])
        ticket.rearm_review_at(head)
        ticket.refresh_from_db(fields=["extra"])
        if reviewed_head(ticket.extra) != head:
            raise _ReviewHeldError(HoldCause.NOT_STAMPED)

    def _settled(self, forge: CodeHostQuery) -> bool:
        state = self._read("the pull request state", forge.pr_merge_state).state.upper()
        if state not in _OPEN_STATES | _SETTLED_STATES:
            raise _ReviewHeldError(HoldCause.STATE_UNKNOWN)
        return state in _SETTLED_STATES

    def _read[T](self, what: str, read: Callable[[], T]) -> T:
        try:
            return read_or_refuse(what, read)
        except EvidenceUnavailableError as exc:
            logger.warning("%s of %s#%d unreadable", what, self.ref.slug, self.ref.pr_id, exc_info=True)
            raise _ReviewHeldError(HoldCause.FORGE_UNREADABLE, what) from exc

    def _forge_head(self) -> str:
        read = live_head_at(slug=self.ref.slug, pr_id=self.ref.pr_id, host_kind=self.ref.host_kind)
        if read.unreadable or not read.sha:
            raise _ReviewHeldError(HoldCause.HEAD_UNREADABLE)
        return read.sha

    def _worktree(self) -> Worktree:
        worktree = review_checkout(self.task.ticket, self.task, repo=self.ref.slug)
        if worktree is None or not (path := worktree.worktree_path) or not Path(path).is_dir():
            raise _ReviewHeldError(HoldCause.NO_CHECKOUT)
        if is_managed_main_clone(path):
            raise _ReviewHeldError(HoldCause.MAIN_CLONE)
        origin_url = git.config_value(repo=path, key="remote.origin.url")
        if not matches_review_origin(origin_url, self.task.ticket.issue_url, self.ref.slug):
            raise _ReviewHeldError(HoldCause.OTHER_ORIGIN, slug_from_remote(origin_url) or "none")
        return worktree

    def _advance(
        self, worktree: Worktree, forge: CodeHostQuery, head: str, local: str, before: CheckoutState
    ) -> tuple[str, str]:
        path = worktree.worktree_path
        unsaved = f"{head}:{before.digest}"
        self._fetch_pull_head(path, head)
        if self._is_ancestor(path, head, local):
            self._require_quiet_checkout(path)
            return local, before.digest
        if not self._is_ancestor(path, local, head):
            raise _ReviewHeldError(HoldCause.UNPUSHED, _at(head), unsaved_state=unsaved)
        self._require_checks(forge)
        self._require_quiet_checkout(path)
        self._require_still_at(path, local, before.digest)
        merge = Hooks.FAST_FORWARD_ONLY.on(["merge", "--ff-only", head])
        self._guarded(HoldCause.UNREADABLE_CHECKOUT, "git merge", partial(git.run_strict, repo=path, args=merge))
        after = self._state(path)
        if after.dirty or self._git(path, "rev-parse", "--verify", "HEAD") != head:
            raise _ReviewHeldError(HoldCause.NOT_LANDED)
        carry_attestation(self.task, worktree, before.digest, after.digest)
        return head, after.digest

    def _require_still_at(self, path: str, head: str, digest: str) -> None:
        if self._state(path).digest != digest or self._git(path, "rev-parse", "--verify", "HEAD") != head:
            raise _ReviewHeldError(HoldCause.CHANGED)

    def _require_checks(self, forge: CodeHostQuery) -> None:
        checks = self._read("the required checks", forge.required_checks_status)
        if checks in REFUSING_CHECK_VERDICTS:
            raise _ReviewHeldError(HoldCause.CHECKS, checks)

    def _fetch_pull_head(self, path: str, head: str) -> None:
        head_ref = self.ref.head_ref
        fetch = partial(
            ForgeGit(path).fetch_here, head_ref, head_ref, env=git_env_non_interactive(), timeout=_FETCH_TIMEOUT_SECONDS
        )
        if (returncode := self._guarded(HoldCause.FETCH_FAILED, "git fetch", fetch).returncode) != 0:
            raise _ReviewHeldError(HoldCause.FETCH_FAILED, f"git exited {returncode}")
        if self._git(path, "rev-parse", "--verify", f"{head_ref}^{{commit}}") != head:
            raise _ReviewHeldError(HoldCause.FETCHED_OTHER)

    def _is_ancestor(self, path: str, ancestor: str, descendant: str) -> bool:
        compare = partial(run_with_status, repo=path, args=["merge-base", "--is-ancestor", ancestor, descendant])
        returncode = self._guarded(HoldCause.NOT_COMPARABLE, "git merge-base", compare).returncode
        if returncode not in {0, 1}:
            raise _ReviewHeldError(HoldCause.NOT_COMPARABLE, f"git exited {returncode}")
        return returncode == 0

    @staticmethod
    def _require_quiet_checkout(path: str) -> None:
        table = read_process_table(exclude_ancestors=True)
        if reason := table.eviction_refuse_reason():
            raise _ReviewHeldError(HoldCause.NO_PROCESS_EVIDENCE, reason)
        if table.holds(Path(path)):
            raise _ReviewHeldError(HoldCause.BUSY)

    def _state(self, path: str) -> CheckoutState:
        return self._guarded(
            HoldCause.UNREADABLE_CHECKOUT, "state", partial(checkout_state, Path(path), ticket=self.task.ticket)
        )

    def _git(self, path: str, *args: str) -> str:
        return self._guarded(
            HoldCause.UNREADABLE_CHECKOUT, f"git {args[0]}", partial(git.run_strict, repo=path, args=list(args))
        )

    @staticmethod
    def _guarded[T](cause: HoldCause, what: str, call: Callable[[], T]) -> T:
        try:
            return call()
        except _GIT_FAILURES as exc:
            raise _ReviewHeldError(cause, f"{what} {type(exc).__name__}") from exc


def carry_attestation(task: Task, worktree: Worktree, before: str, after: str) -> None:
    """Move a checkout's attestation from the state it was attested at to the state the dispatch left it in."""
    worktree.refresh_from_db()
    extra = worktree.get_extra()
    if extra.get("attested_state") != before:
        return
    reanchored = Custody.reanchored(after, Custody.from_extra(extra), task_holder_id(task), task.claimed_by_session)
    worktree.merge_extra(set_keys={"attested_state": after, "checkout_custody": reanchored.as_dict()})


def _at(head: str) -> str:
    return f"at forge head {head[:12]}"


def _identical_holds(task: Task, reason: str) -> int:
    return task.attempts.effective().filter(error=reason).park_observations()


def _record_hold(task: Task, ref: PrRef, held: _ReviewHeldError) -> TaskAttempt:
    subject = f"{ref.slug}#{ref.pr_id}"
    reason = f"{REVIEW_HELD_PREFIX}the review of {subject} waits because {held}"
    logger.warning("Holding the review dispatch of task %s: %s", task.pk, reason)
    with transaction.atomic():
        held_for = ParkOptions(summary=reason)
        attempt = record_park(task, reason=reason, not_before=timezone.now() + _HOLD_RETRY, options=held_for)
        if held.unsaved_state:
            marker = sha256(f"{subject}:{held.unsaved_state}".encode()).hexdigest()[:40]
            DeferredQuestion.record(
                f"[review-hold {subject}] The review waits because {held}. Push or discard that work and "
                "the review runs by itself at the forge head.",
                task_session=task.session,
                dedupe_marker=f"{_QUESTION_MARKER_PREFIX}{marker}",
                step_task=task,
            )
            if _identical_holds(task, reason) >= REPEATED_PARK_THRESHOLD and not ticket_halt_is_current(task.ticket):
                record_ticket_halt(task.ticket, reason=reason)
    return attempt
