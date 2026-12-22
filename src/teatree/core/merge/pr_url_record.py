"""The one write that puts an opened PR on its ticket's record.

TWO paths open a PR for a branch: the ship executor, and the pre-push ``ensure-pr``
hook, which fires from inside a ``push_branch`` that does not carry the ship marker.
Both record the URL here, so a retry after a refusal reads it back and adopts the
existing PR instead of opening a second one. Re-recording is safe by construction —
``merge_extra`` does not append an item the list already holds, and ``record_opened`` is
``get_or_create`` on the url — so the two paths racing over one PR converge rather than
duplicate.
"""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db import transaction

from teatree.utils.pr_branch_index import branch_index_update

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import JSONObject


def forge_pr_url(pr: Mapping[str, object]) -> str:
    """The web URL a forge pull request payload names: the one spelling the ship record and the scanner key by."""
    for field in ("web_url", "html_url"):
        if isinstance(url := pr.get(field), str) and url:
            return url
    return ""


def record_pr_url(ticket: "Ticket", url: str, branch: str, *, pop_keys: Sequence[str] = ()) -> None:
    """Record *url* as *branch*'s PR on *ticket* — the JSON index and the arbiter row.

    + list-append: ``pr_urls`` / ``pr_url_by_branch`` are derived INSIDE
    the locked ``merge_extra`` from the re-read row, never from a run-start
    snapshot — replacing the whole list from a stale one dropped a concurrent
    ship's freshly-appended URL. The per-branch index is what lets a later
    workstream tell whether its OWN PR exists.

    That JSON index is the ticket's own cache; the ``PullRequest`` row is
    what the merge keystone, the board reconcile and the merge-evidence gate
    resolve a PR's owning ticket through. Both are written here, where the ticket
    is in hand and the URL has just been verify-by-re-read confirmed, so a PR that
    merges before the next tick is still attributable to its ticket.

    *pop_keys* clears caller-owned single-ship hints in the same locked write.

    A ticket is ``pr_opened`` some minutes before its request exists, and the sweep may read it then and wait for the
    evidence. The recorded request is that evidence, so the sweep's own wait ends with it.
    """
    append_lists: dict[str, list[object]] = {"pr_urls": [url]} if url else {}
    with transaction.atomic():
        locked = type(ticket).objects.select_for_update().get(pk=ticket.pk)
        extra = locked.extra or {}
        merge_dicts: dict[str, JSONObject] = {}
        removals: list[str | tuple[str, str]] = list(pop_keys)
        if url and branch:
            merge_dicts["pr_url_by_branch"] = cast(
                "JSONObject", branch_index_update(extra.get("pr_url_by_branch"), url, branch)
            )
            if extra.get("unverified_pr_by_branch"):
                pending = branch_index_update(extra["unverified_pr_by_branch"], url, branch)
                merge_dicts["unverified_pr_by_branch"] = cast("JSONObject", pending)
                removals.extend(
                    ("unverified_pr_by_branch", key) for key, recorded in pending.items() if recorded == url
                )
        ticket.merge_extra(append_to_lists=append_lists, merge_into_dicts=merge_dicts, pop_keys=removals)
        if url:
            ticket.release_sweep_wait()

    if url:
        apps.get_model("core", "PullRequest").objects.record_opened(ticket=ticket, url=url, overlay=ticket.overlay)


def record_unverified_pr_url(ticket: "Ticket", url: str, branch: str) -> None:
    """Index *url* for *branch*'s retry only — no ``pr_urls`` entry, no arbiter row — until a re-read confirms it."""
    with transaction.atomic():
        locked = type(ticket).objects.select_for_update().get(pk=ticket.pk)
        entries = branch_index_update((locked.extra or {}).get("unverified_pr_by_branch"), url, branch)
        ticket.merge_extra(merge_into_dicts={"unverified_pr_by_branch": cast("JSONObject", entries)})
