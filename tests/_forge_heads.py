"""What the forge would answer about a merge request's head, standing in for the reader the loops app installs."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from teatree.core.models import ReviewVerdict, Ticket
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError, register_forge_head_reader
from teatree.core.review.posted_threads import PostedThread, said_text
from teatree.utils.url_slug import pr_ref_from_url

_HEADS: dict[str, ForgeHead] = {}
REVIEWED_HEAD = "c" * 40
BLOCKER: dict[str, Any] = {
    "severity": "major",
    "kind": "blocking",
    "file": "app.py",
    "line": 3,
    "summary": "It breaks.",
}


def _read(url: str, *, base_url: str = "") -> ForgeHead:
    if (head := _HEADS.get(url)) is None:
        msg = f"the fake forge knows nothing about {url}"
        raise ForgeHeadUnreadableError(msg)
    return head


@contextmanager
def fake_forge() -> Iterator[None]:
    _HEADS.clear()
    register_forge_head_reader(_read)
    try:
        yield
    finally:
        _HEADS.clear()
        register_forge_head_reader(None)


def forge_shows(
    *mr_urls: str,
    approved: bool = False,
    reviewed_by_factory: bool = False,
    head: str = REVIEWED_HEAD,
    merged: bool = False,
    verdict: str = ReviewVerdict.Verdict.MERGE_SAFE,
) -> None:
    """Each merge request at *head*, approved after that push when *approved*, with the factory's *verdict* there.

    A hold carries one blocking finding, which :func:`forge_blockers` says is posted or not.
    """
    for url in mr_urls:
        _HEADS[url] = ForgeHead(head, approved_at_head=approved, merged=merged)
        if reviewed_by_factory:
            ref = pr_ref_from_url(url)
            assert ref is not None, url
            ReviewVerdict.objects.create(
                ticket=Ticket.objects.get_or_create(issue_url=url, defaults={"role": Ticket.Role.REVIEWER})[0],
                slug=ref.slug,
                pr_id=ref.pr_id,
                reviewed_sha=head,
                verdict=verdict,
                reviewer_identity="cold-reviewer",
                reviewer_identity_normalized="cold-reviewer",
                blast_class="logic",
                gh_verify_result="green",
                findings=[BLOCKER] if verdict == ReviewVerdict.Verdict.HOLD else [],
            )


@contextmanager
def approvable(url: str) -> Iterator[None]:
    """*url* at ``REVIEWED_HEAD`` with the factory's clean review there and green required checks."""
    with fake_forge(), patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"):
        forge_shows(url, reviewed_by_factory=True)
        yield


def forge_approved_by_us(*mr_urls: str) -> None:
    for url in mr_urls:
        _HEADS[url] = replace(_HEADS[url], approved_at_head=True, own_approval_at_head=True)


def forge_blockers(*mr_urls: str, posted: int | None = 1, still_open: bool = True) -> None:
    """Whether each merge request shows the hold's blocker as our own thread; ``None`` leaves the threads unread."""
    thread = PostedThread(
        thread_id="t1",
        file=BLOCKER["file"],
        line=BLOCKER["line"],
        text=said_text(BLOCKER["summary"]),
        is_open=still_open,
        ours=True,
        permalink="",
        label="blocker",
    )
    for url in mr_urls:
        _HEADS[url] = replace(_HEADS[url], threads=None if posted is None else (thread,) * posted)


def forge_head(url: str, head: ForgeHead) -> None:
    _HEADS[url] = head
