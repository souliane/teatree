"""Pre-dispatch forge read-back for the issue-implementer (fleet-safety Stage 1).

A NET, not a mutex. Two teatree instances (a laptop and a headless box) against
one repo keep per-instance databases, so instance B's
:class:`~teatree.core.models.implemented_issue_marker.ImplementedIssueMarker`
claim is invisible to instance A's DB — the cross-instance double-claim site.
Before claiming an issue for auto-implementation, this queries the forge for
live evidence the work already exists. An open request can identify the issue by
branch, title or body. A merged request must carry a closing reference to it.
It closes most of the double-claim window, but it cannot close it:
two instances can still both read "clean" in the same tick before either opens a
PR. The durable fleet mutex is Stage 2 (forge claim refs); this is the
idempotent safety net beneath it.

The read-back reuses the forge call ``MyPrsScanner`` already makes
(``host.list_my_prs``) and the ``<slug>#N`` close-keyword parse the manual-PR
reconciler uses — it is not a new forge client. Matches are scoped to the
issue's forge. Bare numbers belong to the request's repository.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, cast, runtime_checkable
from urllib.parse import urlparse

from teatree.core.backend_protocols import CodeHostBackend
from teatree.types import ForgeListing, RawAPIDict
from teatree.utils.close_keywords import closes_issue_url
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url

logger = logging.getLogger(__name__)

_TRAILING_NUMBER_RE = re.compile(r"(\d+)$")
_DIGIT_RUN_RE = re.compile(r"\d+")


def issue_number(issue_url: str) -> str:
    """The value the deterministic ``<ticket_number>-*`` worktree branch is built from.

    Mirrors ``Ticket.ticket_number`` — the trailing digits of *issue_url* — so
    the read-back derives the branch prefix from the same value the ticket
    intake will. ``""`` when the URL has no usable trailing number, in which
    case the read-back cannot check by branch and falls through to claim.
    """
    match = _TRAILING_NUMBER_RE.search(issue_url)
    if match and match.group(1) != "0":
        return match.group(1)
    return ""


@dataclass(frozen=True, slots=True)
class ReadbackHit:
    """Live forge evidence that an issue's work already exists.

    ``reason`` names which signal matched — a ``<state>_pr_<signal>`` pair where
    ``state`` is ``open`` or ``merged`` and ``signal`` is ``head_branch`` /
    ``body_ref`` / ``closes_ref`` / ``cited_ref``; ``evidence_url`` is the
    offending PR so the skip is auditable.
    """

    reason: str
    evidence_url: str


def _pr_head_branch(raw: RawAPIDict) -> str:
    head = raw.get("head")
    if isinstance(head, dict):
        ref = cast("RawAPIDict", head).get("ref")
        if isinstance(ref, str):
            return ref
    for key in ("source_branch", "head_ref"):
        value = raw.get(key)
        if isinstance(value, str):
            return value
    return ""


def _pr_url(raw: RawAPIDict) -> str:
    for key in ("html_url", "web_url", "url"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _pr_body(raw: RawAPIDict) -> str:
    for key in ("body", "description"):
        value = raw.get(key)
        if isinstance(value, str):
            return value
    return ""


def _pr_title(raw: RawAPIDict) -> str:
    value = raw.get("title")
    return value if isinstance(value, str) else ""


def _body_cites_issue_url(body: str, issue_url: str) -> bool:
    """Does *body* cite *issue_url* as a whole reference?

    A plain substring test binds ``.../issues/42`` to a body citing ``.../issues/420``,
    so an unrelated newer issue's URL skips the older issue as already-worked.
    """
    return re.search(rf"{re.escape(issue_url)}(?!\d)", body) is not None


def _pr_signal(raw: RawAPIDict, *, issue_url: str, ticket_number: str, issue_slug: str, merged: bool) -> str | None:
    """Open requests identify work in progress. A merged request must close this issue on its forge."""
    pr_url = _pr_url(raw)
    ref = pr_ref_from_url(pr_url)
    if ref is None or urlparse(pr_url).netloc.casefold() != urlparse(issue_url).netloc.casefold():
        return None
    number = re.escape(ticket_number)
    body = _pr_body(raw)
    same_repo = ref.slug.casefold() == issue_slug.casefold()
    if same_repo and not merged:
        if re.search(rf"\b{number}\b", _pr_head_branch(raw)):
            return "head_branch"
        if issue_url and _body_cites_issue_url(body, issue_url):
            return "body_ref"
    if closes_issue_url(body, issue_url=issue_url, request=ref):
        return "closes_ref"
    if merged or not same_repo:
        return None
    cite = re.compile(rf"#{number}\b")
    return "cited_ref" if cite.search(_pr_title(raw)) or cite.search(body) else None


def existing_work_for_issue(
    *,
    issue_url: str,
    ticket_number: str,
    open_prs: list[RawAPIDict],
    merged_prs: list[RawAPIDict] | None = None,
    related: Callable[..., list[RawAPIDict]] | None = None,
) -> ReadbackHit | None:
    """Scan the forge's open and merged PRs for proof the issue is already worked; ``None`` means clean.

    A target with no parseable repository cannot match a request.
    """
    return build_readback_index(open_prs, merged_prs or [], related=related).hit_for(
        issue_url=issue_url, ticket_number=ticket_number
    )


@dataclass(frozen=True, slots=True)
class ReadbackIndex:
    """Bucket requests by the ticket numbers they cite and read any unmatched issue's closing relations.

    :func:`existing_work_for_issue` re-reads every PR for every candidate, so intake would
    pay the PRODUCT of two growing sets.
    Each PR is parsed once here instead, and a candidate reads only its own bucket.

    Bucketing is sound because all four signals require the ticket number to appear as a
    maximal digit run: the head-branch and ``#N`` tests are whole-word, ``Closes #N``
    captures greedily, and the issue-URL citation ends at a non-digit
    (:func:`_body_cites_issue_url`). A number absent from a PR's digit runs can therefore
    never match it, so skipping that PR cannot lose a hit.
    """

    #: number -> the PRs citing it, open before merged, forge order preserved within each.
    buckets: dict[str, list[tuple[str, RawAPIDict]]]

    complete: bool = True
    truncated: bool = False
    related: Callable[..., list[RawAPIDict]] | None = None

    def hit_for(self, *, issue_url: str, ticket_number: str) -> ReadbackHit | None:
        """The first signal proving the issue is already worked — :func:`existing_work_for_issue`'s verdict."""
        if not ticket_number:
            return None
        issue_slug = slug_from_issue_or_pr_url(urlparse(issue_url).path)
        if not issue_slug:
            return None
        for state, raw in self.buckets.get(ticket_number, ()):
            signal = _pr_signal(
                raw, issue_url=issue_url, ticket_number=ticket_number, issue_slug=issue_slug, merged=state == "merged"
            )
            if signal is not None:
                if state == "open":
                    return ReadbackHit(f"{state}_pr_{signal}", _pr_url(raw))
                return self._related_hit(issue_url)
        return self._related_hit(issue_url) if self.related is not None or self.truncated else None

    def _related_hit(self, issue_url: str) -> ReadbackHit | None:
        if self.related is None:
            msg = "Incomplete merge request listing"
            raise LookupError(msg)
        for row in self.related(issue_url=issue_url):
            if row.get("state") == "merged" and row.get("closes") is True and (url := _pr_url(row)):
                return ReadbackHit("merged_pr_closes_ref", url)
        return None


def build_readback_index(
    open_prs: list[RawAPIDict],
    merged_prs: list[RawAPIDict],
    *,
    complete: bool = True,
    truncated: bool = False,
    related: Callable[..., list[RawAPIDict]] | None = None,
) -> ReadbackIndex:
    """Bucket open requests by their digit runs, and inspect merged bodies only if the forge cannot list relations."""
    buckets: dict[str, list[tuple[str, RawAPIDict]]] = {}
    if related is not None:
        merged_prs = []
    for state, prs in (("open", open_prs), ("merged", merged_prs)):
        for raw in prs:
            fields = (_pr_head_branch(raw), _pr_title(raw), _pr_body(raw))
            for number in {n for field in fields for n in _DIGIT_RUN_RE.findall(field)}:
                buckets.setdefault(number, []).append((state, raw))
    return ReadbackIndex(buckets=buckets, complete=complete, truncated=truncated, related=related)


@dataclass(frozen=True, slots=True)
class RequestListing:
    rows: list[RawAPIDict]
    complete: bool
    truncated: bool = False
    failed: bool = False


@runtime_checkable
class IntakeListingReader(Protocol):
    def intake_request_listing(self, *, author: str, merged: bool) -> ForgeListing: ...


def fetch_open_prs(host: CodeHostBackend, *, authors: tuple[str, ...]) -> RequestListing:
    if isinstance(host, IntakeListingReader):
        return _union_prs(host.intake_request_listing, authors=authors, kind="list_my_prs", merged=False)
    return _union_prs(host.list_my_prs, authors=authors, kind="list_my_prs", enrich=False)


def fetch_merged_prs(host: CodeHostBackend, *, authors: tuple[str, ...]) -> RequestListing:
    if isinstance(host, IntakeListingReader):
        return _union_prs(host.intake_request_listing, authors=authors, kind="list_my_merged_prs", merged=True)
    return _union_prs(host.list_my_merged_prs, authors=authors, kind="list_my_merged_prs")


def _union_prs(
    lister: Callable[..., list[RawAPIDict] | ForgeListing],
    *,
    authors: tuple[str, ...],
    kind: str,
    **lister_kwargs: object,
) -> RequestListing:
    failed = not authors
    truncated = False
    seen: set[str] = set()
    prs: list[RawAPIDict] = []
    for author in authors:
        try:
            fetched = lister(author=author, **lister_kwargs)
        except Exception:
            failed = True
            logger.warning("forge read-back %s failed for author %s — skipping", kind, author, exc_info=True)
            continue
        listing = fetched if isinstance(fetched, ForgeListing) else ForgeListing(fetched)
        truncated |= listing.truncated
        for raw in listing.rows:
            url = _pr_url(raw)
            if url and url in seen:
                continue
            if url:
                seen.add(url)
            if pr_ref_from_url(url) is None:
                failed = True
                logger.warning("forge read-back %s for author %s listed a request with no identity", kind, author)
            prs.append(raw)
    return RequestListing(prs, not failed and not truncated, truncated, failed)
