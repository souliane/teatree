"""Live ``MergeDataProvider`` implementation for production use.

Resolves a real ``MergeContext`` from a Slack review thread. The chain:
``target_ref`` is the Slack channel ref and ``thread_ref`` the Slack
thread timestamp the merge-approval event arrived on; the thread is read
(``conversations.replies``) and the GitLab MR URL the review-request
message posted there is extracted; from that URL the MR detail and
its approval state are fetched from the GitLab
API; those are mapped onto the immutable ``MergeContext`` the
auto-merge rules judge (see :func:`teatree.merge_gates.merge_rules.judge_merge`).

Field mapping (minimal, faithful to the ``MergeContext``):

``mr_title`` / ``mr_description`` / ``target_branch`` / ``mr_url`` come
from the GitLab MR ``title`` / ``description`` / ``target_branch`` /
``web_url``. ``mr_iid`` is the ``str`` of the GitLab MR ``iid``.
``channel_name`` is the resolved channel **name**: a Slack channel ID
(``Cxxxx`` — what the live webhook persists) is resolved via
``conversations.info``; a ``#name``/bare-name ref is used with a leading
``#`` stripped (see ``_resolve_channel_name``).
``ticket_review_state`` is ``"approved"`` when the GitLab MR
``/approvals`` payload reports no approvals remain (``approvals_left ==
0`` with a non-empty ``approved_by`` — the REST endpoint carries no
reliable top-level ``approved`` boolean), else ``"pending"`` (the
guardrail only ever compares this against the literal ``"approved"``).
``has_blockers`` is true when the MR has merge conflicts or its blocking
discussions are unresolved.

``DefaultOverlay.can_auto_merge`` uses ``LiveMergeDataProvider`` only when no
provider was injected; a test that injects a stub never reaches it.
"""

import re
from collections.abc import Callable

import httpx

from teatree.forge_client import gitlab_client
from teatree.merge_gates.merge_guard_data import MergeContext, MergeDataProvider
from teatree.slack_bot import slack_client
from teatree.types import RawAPIDict

# Slack channel/group/DM IDs: a leading C (public), G (private/group), or D
# (DM) followed by uppercase alphanumerics. A human channel name (e.g.
# ``partner_api`` or ``#review-team``) never matches this — it
# is lowercase / hyphenated and may carry a leading ``#``.
_SLACK_CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{6,}$")


def _resolve_channel_name(target_ref: str, *, client: httpx.Client | None) -> str:
    """Return the bare channel **name** for ``target_ref``.

     The live Slack webhook persists ``event["channel"]`` — a channel **ID**
     (``Cxxxx``) — and the event router passes it straight through as
     ``target_ref``. The partner-channel guard compares against channel
     *names*, so an ID must be resolved via ``conversations.info`` first;
     otherwise the guard compares an ID against a name and never fires.
    A ``#name`` / bare-name ref is used as-is.
    """
    if _SLACK_CHANNEL_ID_RE.match(target_ref):
        return slack_client.get_channel_name(target_ref, client=client)
    return target_ref.lstrip("#")


def _ordered(mr_url: str, detail: RawAPIDict) -> bool:
    from teatree.approvals.colleague_approval import order_stands_in

    return order_stands_in(mr_url, detail) is not None


def _is_mr_approved(approvals: dict, *, ordered: Callable[[], bool] = lambda: False) -> bool:
    """Return True iff the GitLab ``/approvals`` payload reports the MR approved.

    ``GET /merge_requests/:iid/approvals`` does **not** return a reliable
    top-level ``approved`` boolean. It returns ``approvals_required`` (int),
    ``approvals_left`` (int) and ``approved_by`` (list of approvers). The
    MR is approved iff no approvals remain — ``approvals_left == 0`` — and,
    defensively, at least one approver actually approved (a 0-required, but
    not-yet-reviewed MR should not count as approved just because nothing
    is "left"), unless the owner's recorded order stands in for that approver.
    ``approved`` is honoured only as a last-resort fallback for a
    (non-standard) payload that happens to carry it.
    """
    if "approvals_left" in approvals:
        approved_by = approvals.get("approved_by") or []
        raw = approvals["approvals_left"]
        if not isinstance(raw, int):
            return False  # malformed payload -> treat as not-approved (fail-closed)
        return raw == 0 and (bool(approved_by) or ordered())
    # Defensive fallback: some non-REST shapes expose a boolean directly.
    return bool(approvals.get("approved"))


def _resolve_mr_url_and_channel(
    target_ref: str,
    thread_ref: str,
    *,
    client: httpx.Client | None,
) -> tuple[str, str]:
    """Return ``(mr_url, channel_ref)`` for the two caller call shapes.

    The Slack-webhook path passes a Slack channel ref + thread timestamp; the
    GitLab approval poll scanner passes a target branch + the MR ``web_url``.
    When ``thread_ref`` is itself an MR URL it is used directly and no Slack
    thread is read (a branch name is not a Slack channel/ts), so the channel
    stays unconfirmed (``""``) and the downstream channel guard fails closed.
    Otherwise the Slack thread is read and the posted MR URL extracted, with
    ``channel_ref`` left as the Slack ``target_ref``.

    Raises:
        ValueError: when neither path yields a GitLab MR URL.
    """
    direct = gitlab_client.find_mr_url_in_text(thread_ref)
    if direct:
        return direct, ""

    messages = slack_client.read_slack_thread(target_ref, thread_ref, client=client)
    for message in messages:
        mr_url = gitlab_client.find_mr_url_in_text(str(message.get("text", "")))
        if mr_url:
            return mr_url, target_ref
    msg = "Slack thread contains no GitLab MR URL — cannot resolve merge context"
    raise ValueError(msg)


class LiveMergeDataProvider(MergeDataProvider):
    """Fetch merge context from a Slack review thread + the GitLab API."""

    def get_context(  # noqa: PLR6301 — instance method by the MergeDataProvider Protocol contract
        self,
        target_ref: str,
        thread_ref: str,
        *,
        client: httpx.Client | None = None,
    ) -> MergeContext:
        """Resolve a populated ``MergeContext`` for the merge-approval event.

        Args:
            target_ref: Slack channel ref — a ``#name``/bare name, or a
                        Slack channel ID (``Cxxxx``, what the live webhook
                        persists; resolved to a name via conversations.info).
                        On the GitLab approval poll path this is the MR target
                        branch instead.
            thread_ref: The Slack thread timestamp the approval arrived on, OR
                        (on the GitLab approval poll path) the MR ``web_url``.
                        When it is an MR URL the MR is resolved directly and no
                        Slack thread is read; the channel then stays
                        unconfirmed (``""``) and the channel guard fails closed.
            client:     Optional injected ``httpx.Client`` (tests pass a
                        ``MockTransport``-backed client; production passes
                        ``None`` and a short-lived client is built).

        Raises:
            ValueError: when neither call shape yields a GitLab MR URL.
        """
        mr_url, channel_ref = _resolve_mr_url_and_channel(target_ref, thread_ref, client=client)
        if not mr_url:  # pragma: no cover - belt-and-braces; the helper already raises on no URL
            msg = "Slack thread contains no GitLab MR URL — cannot resolve merge context"
            raise ValueError(msg)

        project, iid = gitlab_client.parse_mr_url(mr_url)
        mr = gitlab_client.get_merge_request(project, iid, client=client)
        approvals = gitlab_client.get_mr_approvals(project, iid, client=client)

        mr_title = str(mr.get("title", ""))
        mr_description = str(mr.get("description", ""))

        has_blockers = bool(mr.get("has_conflicts", False)) or not mr.get("blocking_discussions_resolved", True)
        url = str(mr.get("web_url") or mr_url)
        review_state = "approved" if _is_mr_approved(approvals, ordered=lambda: _ordered(url, mr)) else "pending"

        return MergeContext(
            mr_title=mr_title,
            mr_description=mr_description,
            target_branch=str(mr.get("target_branch", "")),
            repo_name=project.rsplit("/", 1)[-1],
            ticket_review_state=review_state,
            channel_name=_resolve_channel_name(channel_ref, client=client),
            mr_url=url,
            mr_iid=str(mr.get("iid") or iid),
            has_blockers=has_blockers,
            head_sha=str(mr.get("sha") or ""),
            labels=tuple(str(label) for label in mr.get("labels") or ()),
            approver_count=len(approvals.get("approved_by") or ()),
        )
