"""A ticket's recorded checkouts on disk, the heads git reads in them, and its open merge requests."""

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.apps import apps

from teatree.core.modelkit.git_observations import checkout_reads, head_at, skip_unread_checkout
from teatree.core.models.plan_only_delta import only_test_plans_changed
from teatree.utils.git_replay import read_git_batch
from teatree.utils.git_worktree_query import is_git_checkout
from teatree.utils.run import TimeoutExpired

if TYPE_CHECKING:
    from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
    from teatree.core.models.pull_request import PullRequest, PullRequestQuerySet
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree


def missing_coding_checkout(ticket: "Ticket") -> bool:
    """A second coding run on an already coded ticket can supply its first checkout."""
    return ticket.state == ticket.State.CODED and not ticket.worktrees.exists()


def has_open_merge_request(ticket: "Ticket") -> bool:
    """Whether *ticket* has a merge request its e2e evidence can be posted on."""
    return open_merge_requests(ticket).exists()


def open_merge_requests(ticket: "Ticket") -> "PullRequestQuerySet":
    pull_requests = cast("type[PullRequest]", apps.get_model("core", "PullRequest"))
    return pull_requests.objects.open_of(ticket)


_PREVIEW: ContextVar["tuple[int, list[Worktree]] | None"] = ContextVar("checkout_preview", default=None)


@contextmanager
def preview_checkouts(ticket: "Ticket", rows: "list[Worktree]") -> Generator[None]:
    """Give the transition's read-ahead the checkouts it will see after registration."""
    token = _PREVIEW.set((ticket.pk, rows) if rows else None)
    try:
        yield
    finally:
        _PREVIEW.reset(token)


def ticket_worktrees(ticket: "Ticket", *, include_parts: bool = True) -> list["Worktree"]:
    if ticket.pk is None:
        return []
    if (preview := _PREVIEW.get()) and preview[0] == ticket.pk:
        return preview[1]
    worktrees = cast("type[Worktree]", apps.get_model("core", "Worktree")).objects.filter(ticket=ticket)
    if not include_parts:
        worktrees = worktrees.filter(part__isnull=True)
    return list(worktrees.order_by("pk"))


def on_disk(paths: Iterable[str]) -> list[str]:
    return [path for path in paths if path and Path(path).is_dir()]


def _checkouts(ticket: "Ticket") -> list[str]:
    return on_disk(worktree.checkout_path for worktree in ticket_worktrees(ticket))


def heads_of(checkouts: Iterable[str]) -> tuple[str, ...]:
    paths = tuple(checkouts)
    heads = read_git_batch("checkout-heads", paths, lambda: tuple(_head_or_blank(path) for path in paths))
    for path, head in zip(paths, heads, strict=True):
        if not head:
            skip_unread_checkout(f"could not read HEAD in {path}")
    return tuple(head for head in heads if head)


def _head_or_blank(path: str) -> str:
    try:
        return head_at(path)
    except TimeoutExpired:
        return ""


class CheckoutHeadReader:
    @staticmethod
    def _read_path(path: str) -> str | None:
        return head_at(path) if path and is_git_checkout(path) else None

    @classmethod
    def read(cls, checkout: "Worktree | None") -> tuple[str, str]:
        """The head and repo a code review of *checkout* is matched on; no checkout names neither."""
        if checkout is None or not checkout.claims_a_path:
            return "", ""
        head = cls._read_path(checkout.checkout_path)
        return ("", "") if head is None else (head, checkout.repo_path)

    @classmethod
    def read_review_path(cls, path: str, *, refusal: str) -> str:
        try:
            head = cls._read_path(path)
        except TimeoutExpired:
            head = None
        if not head:
            skip_unread_checkout(refusal)
        return head or ""

    @classmethod
    def read_for_review(cls, checkout: "Worktree", *, refusal: str) -> tuple[str, str]:
        path = checkout.checkout_path if checkout.claims_a_path else ""
        head = cls.read_review_path(path, refusal=refusal)
        return head, checkout.repo_path if head else ""


def checkout_heads(ticket: "Ticket", *, strict: bool = False) -> tuple[str, ...]:
    with checkout_reads(strict=strict):
        return heads_of(_checkouts(ticket))


def e2e_run_heads(ticket: "Ticket", heads: Iterable[str]) -> list[str]:
    """The heads *heads* and the recorded run heads that stand for them.

    A recorded head stands for a later one on the same history when only ``test-plans/`` changed since.
    """
    wanted = list(heads)
    runs_model = cast("type[E2eMandatoryRun]", apps.get_model("core", "E2eMandatoryRun"))
    recorded = set(runs_model.objects.filter(ticket=ticket).values_list("head_sha", flat=True)).difference(wanted)
    checkouts = _checkouts(ticket)
    standing = [
        run_head
        for run_head in sorted(recorded)
        if any(only_test_plans_changed(path, run_head, head) for path in checkouts for head in wanted)
    ]
    return [*wanted, *standing]


def checkout_paths(ticket: "Ticket") -> list[str]:
    """The ticket's recorded checkouts that exist on disk."""
    return _checkouts(ticket)
