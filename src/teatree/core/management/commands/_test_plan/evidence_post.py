"""The factory's evidence post: the test plan on its merge request and as a note on the ticket's issue."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from teatree.core.backend_protocols import CodeHostBackend, PullRequestHead
from teatree.core.colleague_actions import POST_EVIDENCE
from teatree.core.evidence.test_plan_blocked_gate import check_blocked_body
from teatree.core.issue_hygiene import write_issue_comment
from teatree.core.management.commands._test_plan.evidence_note import (
    ClipEmbeds,
    EvidenceFacts,
    PlanSource,
    SplitFiles,
    embed_clips,
    plan_section,
    render_evidence_body,
    split_files,
)
from teatree.core.management.commands._test_plan.evidence_request import EvidencePost, with_run_files
from teatree.core.management.commands._test_plan.mr_post import (
    MrTestPlanPost,
    NotePictures,
    TestPlanMediaError,
    cleared_mr_post,
    find_existing_note,
    note_link,
    publish_cleared_mr_post,
    render_mr_note_body,
)
from teatree.core.management.commands._test_plan.state import evidence_heads, has_evidence_marker, render_head_stamp
from teatree.core.merge.host_kind import pr_web_url_for_repo_slug
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.models.e2e_mandatory_run import is_note_link
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_issue
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils.url_slug import pr_ref_from_url, project_slug_from_ref

__all__ = ["EvidencePost", "note_link", "post_evidence"]

_ISSUE_NOTE_ACTION = POST_EVIDENCE


def _pull_request(request: EvidencePost) -> PullRequest | None:
    rows = PullRequest.objects.filter(iid=str(request.mr_iid))
    if request.repo:
        rows = rows.filter(repo=project_slug_from_ref(request.repo) or request.repo)
    matches = list(rows[:2])
    return matches[0] if len(matches) == 1 else None


def _live_head(host: CodeHostBackend, post: MrTestPlanPost, *, write_out: Callable[[str], None]) -> str:
    """The merge request's head as the forge reports it, or ``""`` (said aloud) when it cannot be read."""
    read = guarded_read(
        "the head of the MR", lambda: host.fetch_live_head_sha(slug=post.repo, pr_id=post.mr_iid), neutral=""
    )
    head = str(read.value)
    if is_commit_sha(head):
        return head.lower()
    write_out(f"  Head of !{post.mr_iid} not readable: the note names no commit, so no run can be recorded against it")
    return ""


def _refuse_reserved_markers(request: EvidencePost) -> None:
    text = "\n".join((request.title, request.body, *request.files))
    if evidence_heads(text):
        msg = "the plan names a head itself; the merge request's head is added when the note is posted"
        raise OutboundBlockedError(msg)
    if has_evidence_marker(text):
        msg = "the plan carries a reserved evidence marker; posting adds the marker"
        raise OutboundBlockedError(msg)


def _is_generated(request: EvidencePost, kept: SplitFiles) -> bool:
    return bool(
        request.specs
        or request.result
        or request.target
        or request.tenant
        or request.plan_file
        or kept.clips
        or kept.other
    )


def _naming(body: str, head: str) -> str:
    return "\n\n".join(part for part in (body, render_head_stamp(head_sha=head)) if part) if head else body


def _needs(request: EvidencePost) -> str:
    pull_request = _pull_request(request)
    inputs = None if pull_request is None else pull_request.ticket.e2e_gate_inputs(repo=pull_request.repo)
    if inputs is None:
        return ""
    return inputs.unread_requirements or "; ".join(leg.label for leg in inputs.required_legs)


def _generated(
    host: CodeHostBackend, request: EvidencePost, source: PlanSource, kept: SplitFiles, clips: ClipEmbeds
) -> str:
    plan = plan_section(host, source) if request.plan_file else ""
    receipt = request.receipt
    facts = EvidenceFacts(
        request.specs,
        request.result,
        request.target,
        receipt.ran_at if receipt is not None else datetime.now(UTC),
        request.tenant,
        _needs(request),
        lane=receipt.lane if receipt is not None else "",
    )
    return render_evidence_body(facts, plan=plan, other_files=kept.other, notes=request.body, clips=clips)


def _issue_note(
    host: CodeHostBackend,
    *,
    ticket: Ticket,
    request: EvidencePost,
    head: PullRequestHead,
    write_out: Callable[[str], None],
) -> str:
    issue_url = ticket.issue_url
    pictures = NotePictures(host, project_slug_from_ref(issue_url), head)
    captures = pictures.captures
    embeds = [pictures.embed(filepath, label=Path(filepath).name) for filepath in request.files]
    marker_id = request.note_key or issue_url
    body = render_mr_note_body(title=request.title, body=request.body, embeds=embeds, marker_id=marker_id)
    check_blocked_body(body, issue_url)
    existing = find_existing_note(host.list_issue_comments(issue_url=issue_url), ticket_id=marker_id)
    if existing:
        write_out(f"  Updating existing ticket note {existing.comment_id}")
        captures.retire(ticket, note_link(issue_url, {"id": existing.comment_id}))
    note = write_issue_comment(
        host=host,
        issue_url=issue_url,
        body=body,
        action=_ISSUE_NOTE_ACTION,
        comment_id=existing.comment_id if existing else None,
    )
    url = note_link(issue_url, {"id": existing.comment_id, **note} if existing else note)
    if is_note_link(url):
        # The issue writer scrubs the submitted text. Only its returned body proves which embeds survived.
        captures.record(ticket, url, str(note.get("body", "")))
    return url


def _prepare_post(
    pictures: NotePictures, request: EvidencePost, source: PlanSource, write_out: Callable[[str], None]
) -> EvidencePost:
    if (receipt := request.receipt) is not None:
        ref = pr_ref_from_url(source.mr_url)
        if ref is None or ref.slug.casefold() != source.repo.casefold() or not receipt.matches_head(ref, source.head):
            msg = "The lane receipt belongs to a different repository or merge request head."
            raise OutboundBlockedError(msg)
        if receipt.posted_url and receipt.posted_url.partition("#")[0] != source.mr_url:
            msg = "The lane receipt is already posted on a different merge request."
            raise OutboundBlockedError(msg)
    kept = split_files(request.files)
    body = request.body
    if _is_generated(request, kept):
        clips = embed_clips(pictures, kept.clips)
        for line in clips.not_embedded:
            write_out(f"  Not embedded: {line}")
        body = _generated(pictures.host, request, source, kept, clips)
    return replace(request, body=_naming(body, source.head), files=kept.images)


def post_evidence(
    host: CodeHostBackend, request: EvidencePost, *, write_out: Callable[[str], None]
) -> dict[str, object]:
    """Post the plan on the MR and, when the MR belongs to a ticket whose issue is ours, on that issue.

    Both notes name the MR's head as the forge reports it, which is what a recorded run is checked against.
    The MR's repository is the ticket's pull request row, or ``--repo``; there is no default repository. The
    issue note stays out of a colleague's issue, and off one whose readers cannot see the pictures: it is skipped,
    and the skip is reported.
    """
    request.refuse_files_not_here()
    pull_request = _pull_request(request)
    repo = request.repo or (pull_request.repo if pull_request else "")
    if not repo:
        msg = f"no pull request !{request.mr_iid} is recorded on a ticket; name its repository with --repo"
        raise OutboundBlockedError(msg)
    _refuse_reserved_markers(request)
    request = with_run_files(request)
    post, on_behalf = cleared_mr_post(
        host,
        MrTestPlanPost(repo=repo, mr_iid=request.mr_iid, title=request.title, body=request.body, files=request.files),
    )
    head = _live_head(host, post, write_out=write_out)
    pr_url = pull_request.url if pull_request else pr_web_url_for_repo_slug(post.repo, post.mr_iid)
    pictures = NotePictures(host, post.repo, PullRequestHead(post.repo, head))
    source = PlanSource(post.repo, request.mr_iid, pr_url, head, request.plan_file)
    request = _prepare_post(pictures, request, source, write_out)
    result = publish_cleared_mr_post(
        host,
        replace(post, body=request.body, files=request.files, note_key=request.note_key),
        on_behalf=on_behalf,
        write_out=write_out,
        pictures=pictures,
    )
    mr_note_url = note_link(pr_url, result)
    receipt = request.receipt
    if receipt is not None and (not is_note_link(mr_note_url) or not receipt.remember_publication(mr_note_url)):
        msg = "Could not link the lane receipt to its published merge request note."
        raise OutboundBlockedError(msg)
    outcome: dict[str, object] = {**result, "mr_note_url": mr_note_url, "issue_note_url": "", "head_sha": head}
    if pull_request is not None:
        try:
            require_self_authored_issue(host=host, issue_url=pull_request.ticket.issue_url)
            outcome["issue_note_url"] = _issue_note(
                host, ticket=pull_request.ticket, request=request, head=pictures.head, write_out=write_out
            )
        except (ExternalIssueRefusedError, OutboundBlockedError, TestPlanMediaError) as refusal:
            write_out(f"  Ticket note skipped: {refusal}")
    outcome["posted_url"] = mr_note_url if receipt is not None else outcome["issue_note_url"] or mr_note_url
    return outcome
