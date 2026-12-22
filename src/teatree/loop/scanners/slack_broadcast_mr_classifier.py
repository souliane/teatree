"""Production MR-state classifier for the Slack broadcast scanner.

The broadcast scanner
(:class:`teatree.loop.scanners.slack_broadcasts.SlackBroadcastsScanner`) is
injected with an ``MrStateClassifier`` — a function mapping MR/PR URLs to
per-URL :class:`~teatree.loop.scanners.slack_broadcasts.MrState` records. This
module holds the production implementation: :class:`ForgeMrStateClassifier`
reads GitLab through HTTP, then turns each payload into a verdict.
"""

import logging
from collections.abc import Sequence
from typing import cast
from urllib.parse import quote

import httpx

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.overlay_api import gitlab_api_for
from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, ApprovalState, approval_granted
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.intake.forge_payload import author_of
from teatree.forge_credentials import ForgeTokenState, resolve_url_token
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, classify_http_error
from teatree.loop.scanners.slack_broadcasts import MrState
from teatree.types import RawAPIDict
from teatree.url_classify import Forge, forge_of, repo_and_iid
from teatree.utils.run import CommandFailedError
from teatree.utils.throttled_log import warn_throttled

__all__ = ["ForgeMrStateClassifier"]

logger = logging.getLogger(__name__)


def _classifier_error(error_class: ScannerErrorClass, detail: str) -> ScannerError:
    """Build the :class:`ScannerError` the classifier raises on a non-verdict failure."""
    return ScannerError(scanner="slack_broadcasts", error_class=error_class, detail=detail)


def _classifier_str(data: RawAPIDict, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _classifier_int(data: RawAPIDict, key: str) -> int:
    value = data.get(key)
    return value if isinstance(value, int) else 0


def _classifier_head_sha(data: RawAPIDict, *, key: str) -> str:
    """The MR's head commit from the payload the classifier already fetched.

    GitLab MR JSON carries the head at top-level ``sha``
    with ``diff_refs.head_sha`` as the authoritative sibling. An unreadable
    value degrades to ``""`` — a fail-open "unknown head" the re-review path
    never mistakes for a moved head.
    """
    direct = data.get(key)
    if isinstance(direct, str) and direct:
        return direct
    diff_refs = data.get("diff_refs")
    if isinstance(diff_refs, dict):
        nested = cast("RawAPIDict", diff_refs).get("head_sha")
        if isinstance(nested, str):
            return nested
    return ""


def _classifier_author(data: RawAPIDict, *, key: str) -> str:
    """The forge author's username from ``data["author"][key]`` (GitLab ``username``)."""
    author = data.get("author")
    if not isinstance(author, dict):
        return ""
    value = cast("RawAPIDict", author).get(key)
    return value if isinstance(value, str) else ""


def _gitlab_formally_approved(api: GitLabAPI, project: str, iid: str) -> bool | None:
    """The forge's approvals endpoint read through ``approval_granted``, the bar ``PrApprovalScanner`` applies.

    ``None`` is an unreadable endpoint: it may keep a ✅ from going on, never take one off.
    """
    try:
        payload = api.get_json(f"projects/{quote(project, safe='')}/merge_requests/{iid}/approvals")
    except (httpx.HTTPError, ValueError) as exc:
        key = f"broadcast-approvals-unreadable:{project}"
        warn_throttled(logger, key, "GitLab approvals read for %s!%s failed: %s", project, iid, exc)
        return None
    if not isinstance(payload, dict):
        return None
    approved_by = payload.get("approved_by")
    return approval_granted(
        ApprovalState(
            approvals_left=_classifier_int(payload, "approvals_left"),
            approved_by=[str(entry) for entry in approved_by] if isinstance(approved_by, list) else [],
            unresolved_resolvable=0,
        )
    )


class ForgeMrStateClassifier:
    """Production :class:`MrStateClassifier` for GitLab merge requests and GitHub pull requests.

    GitLab metadata is read over the token-authenticated HTTP backend. The classifier reads
    ``state`` (merged-or-not) and an approval flag, merged or not: a GitLab MR needs a
    formal approval (a thumbs-up award is not one).

    A GitHub URL is read through its own forge's code host (:func:`code_host_for_url`); no login
    for it is a :class:`ScannerError`, never ``merged=False``.

    Transient vs verdict: ``merged=False`` is a *verdict* — the read
    ran, returned a parseable payload, and the MR was not merged — so the
    scanner may safely dispatch a reviewer / seed a nag row for it. A
    FAILURE to reach that verdict (an expired
    token, an HTTP error, or invalid JSON) is NOT a verdict:
    the classifier raises :class:`ScannerError` so the dispatcher records
    the degradation and skips the tick, instead of silently
    classifying a possibly-MERGED MR as open — which would nag reviewers
    about already-landed work. A URL that is not a recognised MR (unparsable
    forge / IID) stays ``merged=False`` (it is a deterministic non-match, not
    a transient failure).

    Every token is resolved from the overlay owning the URL. The owning
    overlay also supplies the GitLab API host.
    """

    def __call__(self, urls: Sequence[str]) -> list[MrState]:
        return [self._classify_one(url) for url in urls]

    def _classify_one(self, url: str) -> MrState:
        forge = forge_of(url)
        if forge is Forge.GITLAB:
            return self._classify_gitlab(url)
        if forge is Forge.GITHUB:
            return self._classify_github(url)
        return MrState(url=url, merged=False, approved=False)

    @staticmethod
    def _classify_github(url: str) -> MrState:
        parsed = repo_and_iid(url)
        if parsed is None:
            return MrState(url=url, merged=False, approved=False)
        slug, number = parsed
        host = code_host_for_url(url)
        if host is None:
            raise _classifier_error(ScannerErrorClass.AUTH, f"no GitHub login can read {url!r}")
        try:
            merge = host.fetch_pr_merge_state(slug=slug, pr_id=number)
            approvals = host.get_mr_approvals(repo=slug, pr_iid=number)
            facts, head = (
                host.fetch_pr_ownership_facts(slug=slug, pr_id=number),
                host.fetch_live_head_sha(slug=slug, pr_id=number),
            )
        except (httpx.HTTPError, CommandFailedError, ValueError) as exc:
            raise _classifier_error(ScannerErrorClass.UNKNOWN, f"GitHub PR {url!r}: {type(exc).__name__}") from exc
        if not merge.state:
            raise _classifier_error(ScannerErrorClass.UNKNOWN, f"GitHub PR {url!r} has no readable state")
        return MrState(
            url=url,
            merged=merge.state == "MERGED",
            approved=approval_granted(approvals) if "count" in approvals else None,
            author_username=author_of(facts),
            head_sha="" if head == HEAD_SHA_UNREADABLE else head,
            forge_facts=facts,
        )

    @staticmethod
    def _classify_gitlab(url: str) -> MrState:
        parsed = repo_and_iid(url)
        if parsed is None:
            return MrState(url=url, merged=False, approved=False)
        project, iid_num = parsed
        iid = str(iid_num)
        resolution = resolve_url_token(url, credential="gitlab_token")
        if resolution.state is not ForgeTokenState.TOKEN or not resolution.token:
            raise _classifier_error(
                ScannerErrorClass.AUTH,
                f"{resolution.setting} for {url!r} is {resolution.state.value}: {resolution.detail}",
            )
        try:
            api = gitlab_api_for(resolution)
            payload = api.get_json(f"projects/{quote(project, safe='')}/merge_requests/{iid}")
        except (httpx.HTTPError, ValueError) as exc:
            raise _classifier_error(classify_http_error(exc), f"GitLab MR {url!r}: {exc}") from exc
        if not isinstance(payload, dict):
            raise _classifier_error(ScannerErrorClass.UNKNOWN, f"GitLab MR {url!r} returned non-object JSON")
        data = payload
        state = _classifier_str(data, "state").lower()
        merged = state in {"merged", "closed_as_merged"}
        author_username = _classifier_author(data, key="username")
        return MrState(
            url=url,
            merged=merged,
            approved=_gitlab_formally_approved(api, project, iid),
            author_username=author_username,
            head_sha=_classifier_head_sha(data, key="sha"),
            forge_facts=data,
        )
