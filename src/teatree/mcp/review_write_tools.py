"""The MCP review-post write tools — the anchored/batched surface over the gated seam.

Split out of :mod:`teatree.mcp.write_tools` (module-health LOC ceiling): these
share one concern — turning an MCP call's finding payload into the seam's
:class:`~teatree.mcp.review_seam.SeamNote` and refusing a malformed one before any
network call. Registration stays in ``write_tools`` beside every other tool, exactly
as the handler bodies for the command-shaped writes do.

All three tools take the SAME finding shape — ``{note, anchor, evidence,
force_general, allow_bloat}`` — so the single-post tools are the batch at arity one
and there is one thing to learn rather than three. It is a mapping rather than a
spread of keyword arguments because the fields belong to the FINDING, not to the
call: the batch has always carried them per entry, and a review posts N findings.

``evidence`` / ``force_general`` / ``allow_bloat`` are the same per-call gate inputs
the CLI carries as ``--evidence-json`` / ``--force-general`` / ``--allow-bloat``.
They are on this surface because their gates run here too: without ``evidence`` the
gate refuses every "X is wrong / broken / missing" body, which is most of what
a real review has to say, and the finding would have to go back to the CLI these
tools exist to replace.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, cast

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError

from teatree.agents.live_mailbox_client import MailboxClient, MailboxError
from teatree.core.models import Task
from teatree.core.models.merge_clear import ClearIssuanceError
from teatree.core.models.operator_identity import current_identity
from teatree.mcp.access import CallerKind, asked_by_signed_in_person, current_caller
from teatree.mcp.review_seam import InlineAnchor, SeamNote, review_post_seam
from teatree.mcp.write_tool_run import run_command
from teatree.types import AskerLevel
from teatree.utils.discussion_id import discussion_id_refusal

_ANCHOR_REFUSAL = (
    "Refusing: anchor must be 'path/to/file.py:LINE' (an added line of the MR diff). "
    "Omit it to post a general (MR-wide) note."
)
_BAD_INPUT = 2
_EVIDENCE_REFUSAL = "Refusing: 'evidence' must be a JSON object or its JSON string, got {kind}."
# Distinct wording from `_EVIDENCE_REFUSAL`: the shape was right, so telling the caller the
# type is wrong sends them to fix the one thing that is not.
_UNSERIALISABLE_EVIDENCE_REFUSAL = (
    "Refusing: 'evidence' is a mapping json cannot serialise — {error}. "
    "Use JSON-native values only (string, number, boolean, null, array, object)."
)


def _parse_anchor(anchor: str) -> InlineAnchor | str | None:
    """``"path:line"`` → ``(path, line)``; blank → ``None`` (general note); malformed → the refusal text."""
    if not anchor.strip():
        return None
    path, _, line = anchor.strip().rpartition(":")
    # ASCII digits only. ``str.isdigit`` also admits Unicode digit forms no diff line
    # number is ever written in, and ``int()`` splits them two ways: "²" RAISES out of
    # the tool handler instead of returning this refusal, and "٤" parses quietly as 4 —
    # an anchor landing on a line the caller never named.
    if not path or not line.isascii() or not line.isdigit() or int(line) < 1:
        return _ANCHOR_REFUSAL
    return path, int(line)


def _file_line(finding: dict[str, Any]) -> str:
    """The ``file`` and ``line`` keys the tool descriptions name, read as the ``path:line`` anchor they spell."""
    file, line = str(finding.get("file") or "").strip(), str(finding.get("line") or "").strip()
    return f"{file}:{line}" if file and line else ""


def _evidence_json(raw: object) -> str | None:
    """The record as JSON text; ``None`` when *raw* is not a record at all.

    ``finding`` is itself a mapping whose other values are real objects, so a mapping is
    the shape a model naturally passes for ``evidence`` too. ``str()`` on one yields a
    Python repr with single quotes, which ``FindingEvidence.from_json`` rejects — so the
    finding class the batch exists to post could not be posted in its natural shape.
    Anything that is neither a mapping nor a string is REFUSED rather than stringified:
    accepting a mapping must not widen into accepting anything. A mapping json cannot
    serialise raises here; mapping that to a refusal is :func:`_seam_note`'s job, since it
    is the one function that already turns a bad payload into refusal text.
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        return json.dumps(raw)
    return None


def _seam_note(finding: dict[str, Any]) -> SeamNote | str:
    """Build the seam's record from one finding payload, or the refusal it earned."""
    note = str(finding.get("note", "")).strip()
    if not note:
        return "Refusing: the finding carries no 'note'."
    parsed = _parse_anchor(str(finding.get("anchor") or _file_line(finding)))
    if isinstance(parsed, str):
        return parsed
    raw_evidence = finding.get("evidence")
    try:
        evidence_json = _evidence_json(raw_evidence)
    except (TypeError, ValueError) as err:
        return _UNSERIALISABLE_EVIDENCE_REFUSAL.format(error=err)
    if evidence_json is None:
        return _EVIDENCE_REFUSAL.format(kind=type(raw_evidence).__name__)
    return SeamNote(
        note=note,
        anchor=parsed,
        evidence_json=evidence_json,
        force_general=bool(finding.get("force_general")),
        allow_bloat=bool(finding.get("allow_bloat")),
    )


async def _review_post_comment(repo: str, mr: int, finding: dict[str, Any], *, live: bool = False) -> dict[str, Any]:
    """Post one review comment, published live, never left as a draft; inline when the finding names an anchor.

    `finding` takes the shape one `review_post_comments` entry takes: the inline anchor (`file`, `line`) and `evidence`,
    the record as a JSON object or its JSON string. On our own merge requests (authored by the owner or a bot
    `self_forge_identities` declares ours on that host; a trusted colleague is not ours) it is published in every
    posture with no authorization. On a colleague's merge request the posture decides: present publishes it, afk and
    maintenance refuse it until `t3 review authorize <repo>!<mr> --approver <user-id>` records the owner's
    authorization. A refusal never falls back to a draft. `live` is accepted and changes nothing. Without `evidence` a
    'X is wrong / broken / missing' body is refused.
    """
    built = _seam_note(finding)
    if isinstance(built, str):
        return {"message": built, "code": _BAD_INPUT}
    message, code = await sync_to_async(
        lambda: review_post_seam(repo).post_comment(repo, mr, built, live=live),
        thread_sensitive=True,
    )()
    return {"message": message, "code": code}


async def _review_post_comments(
    repo: str, mr: int, comments: list[dict[str, Any]], *, live: bool = False
) -> dict[str, Any]:
    """Post a whole review's findings on one MR in a single gated batch, published live, never left as a draft.

    Prefer this over repeated `review_post_comment` calls. Every body runs the gates a single `review_post_comment`
    runs: an entry takes the inline anchor (`file`, `line`) and `evidence`, the record as a JSON object or its JSON
    string; a general note beside inline findings is refused unless it sets `force_general`, and a bloated body unless
    it sets `allow_bloat`. One authorization covers the review where one is needed. On our own merge requests (authored
    by the owner or a bot `self_forge_identities` declares ours on that host; a trusted colleague is not ours) it is
    published in every posture with no authorization. On a colleague's merge request the posture decides: present
    publishes it, afk and maintenance refuse it until `t3 review authorize <repo>!<mr> --approver <user-id>` records the
    owner's authorization. A refusal never falls back to a draft. `live` is accepted and changes nothing.
    """
    notes: list[SeamNote] = []
    for index, comment in enumerate(comments, start=1):
        built = _seam_note(comment)
        if isinstance(built, str):
            return {"message": f"Refusing: comment {index}: {built}", "code": _BAD_INPUT}
        notes.append(built)
    message, code = await sync_to_async(
        lambda: review_post_seam(repo).post_comments(repo, mr, notes, live=live),
        thread_sensitive=True,
    )()
    return {"message": message, "code": code}


async def review_reply_to_discussion(repo: str, mr: int, discussion_id: str, body: str) -> dict[str, Any]:
    """Reply in one discussion thread of a merge request, the route `t3 review reply-to-discussion` takes.

    On a merge request the owner authored it posts as their own voice; on a colleague's one the recorded on-behalf
    approval for this repo and merge request decides, and a refusal names what is missing.
    """
    if refusal := discussion_id_refusal(discussion_id):
        return {"message": refusal, "code": _BAD_INPUT}
    message, code = await sync_to_async(
        lambda: review_post_seam(repo).reply_to_discussion(repo, mr, discussion_id, body), thread_sensitive=True
    )()
    return {"message": message, "code": code}


async def review_resolve_discussion(repo: str, mr: int, discussion_id: str, *, resolved: bool = True) -> dict[str, Any]:
    """Mark one discussion thread resolved (``resolved`` false reopens it), as `t3 review resolve-discussion` does.

    Resolving is visible to colleagues, so it passes the same on-behalf gate as a reply.
    """
    if refusal := discussion_id_refusal(discussion_id):
        return {"message": refusal, "code": _BAD_INPUT}
    message, code = await sync_to_async(
        lambda: review_post_seam(repo).resolve_discussion(repo, mr, discussion_id, resolved=resolved),
        thread_sensitive=True,
    )()
    return {"message": message, "code": code}


async def _calling_identity() -> str:
    """The signed-in person, or the task bound to the calling run's mailbox."""
    if person := current_identity():
        return person
    client = MailboxClient.from_env()
    if client is None:
        return ""
    try:
        task_id = await client.task_id()
    except MailboxError as error:
        msg = f"the calling task could not be identified: {error}"
        raise ToolError(msg) from error
    session = await sync_to_async(lambda: Task.objects.select_related("session").get(pk=task_id).session)()
    return session.recording_identity()


async def _review_approve(repo: str, mr: int, forge: str = "") -> dict[str, Any]:
    """Approve a pull or merge request as the consenting operator, the route `t3 review approve` takes.

    A signed-in caller acts through their own forge grant and a recorded consent for this merge request.
    Each approval uses the consent once and writes an audit row. The caller must be independent of the change.
    """
    actor = current_caller()
    if actor.kind is CallerKind.PERSON and actor.role is AskerLevel.COLLEAGUE and not asked_by_signed_in_person():
        return {"message": "Sign in over HTTPS to approve with your own forge account.", "code": 1}
    caller = await _calling_identity()
    message, code = await sync_to_async(
        lambda: review_post_seam(repo).approve(repo, mr, forge=forge, caller=caller), thread_sensitive=True
    )()
    return {"message": message, "code": code}


async def _ticket_clear(pr_id: int, slug: str, reviewed_sha: str, forge: str = "") -> dict[str, Any]:
    """Issue the single-use CLEAR that lets `pr_merge` merge an approved pull request at its reviewed head.

    Runs `t3 <overlay> ticket clear` with the fields of the merge-safe verdict a different reviewer recorded at
    `reviewed_sha`: the reviewer, the blast class and the check result come from that record, never from the call.
    It refuses without such a verdict, when a hold stands, for a caller that ran the work, and for a substrate change
    (its human authorization is recorded on the CLI). Returns the CLEAR it issued, which `pr_merge` takes by id.
    """
    from teatree.core.merge.attestation import clear_basis

    caller = await _calling_identity()
    try:
        basis = await sync_to_async(
            lambda: clear_basis(caller, slug=slug, pr_id=pr_id, reviewed_sha=reviewed_sha), thread_sensitive=True
        )()
    except ClearIssuanceError as error:
        msg = f"CLEAR refused: {error}"
        raise ToolError(msg) from error
    return await sync_to_async(
        lambda: cast(
            "dict[str, Any]",
            run_command("ticket", "clear", pr_id, slug, reviewed_sha=reviewed_sha, forge=forge, **asdict(basis)),
        ),
        thread_sensitive=True,
    )()
