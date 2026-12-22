"""Host-facing MR/PR test-plan poster.

The only surface a test plan is still POSTED on. A ticket's own test plan is a
file in the e2e repo (:mod:`.file_store` / :mod:`.write`), so the note-matching,
upload-verification and comment helpers this poster needs live here rather than
in a shared module with no other consumer.
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from teatree.core.backend_protocols import CodeHostBackend, PullRequestHead
from teatree.core.colleague_actions import POST_EVIDENCE
from teatree.core.evidence.capture_receipts import CapturedUploads, CaptureVersion
from teatree.core.evidence.test_plan_blocked_gate import check_blocked_body
from teatree.core.management.commands._test_plan.render import (
    PlanState,
    TestPlanValidationError,
    find_ticket_marker,
    parse_state_blob,
    render_ticket_marker,
)
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.host_kind import forge_for_repo_slug, pr_web_url_for_repo_slug
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.models.e2e_mandatory_run import is_note_link
from teatree.core.models.plan_artifact import resolve_gated_ticket
from teatree.core.on_behalf_gate_recorded import (
    OnBehalfPostBlockedError,
    on_behalf_block_message,
    require_on_behalf_approval,
)
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.core.send_proxy import OutboundBlockedError, route_forge_write
from teatree.types import RawAPIDict
from teatree.utils.forge import note_url
from teatree.utils.url_slug import project_slug_from_ref

__all__ = [
    "ExistingNote",
    "MrTestPlanPost",
    "NotePictures",
    "TestPlanMediaError",
    "cleared_mr_post",
    "find_existing_note",
    "note_link",
    "post_mr_test_plan_comment",
    "publish_cleared_mr_post",
    "render_mr_note_body",
]

# The wire action key for the MR/PR-surface poster. It stays ``post_evidence``
# (NOT renamed to ``post_test_plan``): it is the PERSISTED value on live
# ``OnBehalfApproval`` rows and in ``on_behalf_post:<target>:post_evidence``
# BotPing idempotency keys, so the concept rename is user-facing only.
_MR_ON_BEHALF_ACTION = POST_EVIDENCE


@dataclass(frozen=True, slots=True)
class MrTestPlanPost:
    """The validated CLI inputs for :func:`post_mr_test_plan_comment`.

    Bundles the flat ``pr post-test-plan`` flags into one value so the poster and
    its create-or-update helper stay within the argument-count gate. ``target``
    is the on-behalf / forge-write identity (``<repo>!<mr_iid>``). The note's
    hidden marker uses that identity for a plan and ``note_key`` for a lane receipt.
    """

    repo: str
    mr_iid: int
    title: str = "Test Plan"
    body: str = ""
    files: list[str] = field(default_factory=list)
    note_key: str = ""

    @property
    def target(self) -> str:
        return f"{self.repo}!{self.mr_iid}"


class TestPlanMediaError(TestPlanValidationError):
    """An uploaded artifact would not render in the posted note.

    Raised by the post-upload existence gate when an embedded media URL does
    not resolve (non-200) or the fetched bytes are not the expected medium — so
    "posted" can never mean "returned 201 but referenced a missing upload".
    """

    __test__ = False  # not a pytest test class (name starts with 'Test')


@dataclass(frozen=True, slots=True)
class ExistingNote:
    comment_id: int
    state: PlanState
    has_media: bool = False


def find_existing_note(comments: list[RawAPIDict], *, ticket_id: str) -> ExistingNote | None:
    """Return the first comment whose marker matches *ticket_id*, or ``None``."""
    for comment in comments:
        body = str(comment.get("body", ""))
        if not find_ticket_marker(body, ticket_id=ticket_id):
            continue
        comment_id = _comment_id(comment)
        if comment_id:
            return ExistingNote(comment_id=comment_id, state=parse_state_blob(body), has_media="![" in body)
    return None


def _comment_id(result: RawAPIDict) -> int:
    """Extract the integer comment id from a host create response."""
    raw = result.get("id")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return 0


def note_link(base_url: str, note: RawAPIDict) -> str:
    note_id = _comment_id(note)
    return note_url(base_url, note_id) if base_url and note_id > 0 and not note.get("error") else ""


@dataclass(frozen=True, slots=True)
class NotePictures:
    """The pictures and clips a note on *repo* shows about the merge request at *head*."""

    host: CodeHostBackend
    repo: str
    head: PullRequestHead
    captures: CapturedUploads = field(default_factory=CapturedUploads)

    def embed(self, filepath: str, *, label: str) -> str:
        """Give one artifact an address the note can show, existence-check it, and return its embed.

        The existence gate: the host fetches the artifact back through its token-authenticated route and
        magic-byte-checks the content, so the note is never posted referencing a missing picture. What the markdown
        embeds is the host's choice: on GitLab the **relative** ``/uploads/<secret>/<file>`` reference its scanner
        claims on save (the absolute form is not claimed and 404s in a browser), on GitHub the file's address in *head*.
        """
        version = CaptureVersion.read(Path(filepath))
        upload = self.host.upload_file(repo=self.repo, filepath=filepath, head=self.head)
        verification = self.host.verify_upload(repo=self.repo, upload=upload)
        if not verification.ok:
            msg = f"Test plan {label} ({Path(filepath).name}) failed the upload check: {verification.detail}"
            raise TestPlanMediaError(msg)
        embed = f"![{label}]({verification.embed_url})"
        self.captures.remember(version, embed)
        return embed


def render_mr_note_body(*, title: str, body: str, embeds: list[str], marker_id: str) -> str:
    """Assemble the PR/MR test-plan comment body with the hidden idempotency marker.

    The hidden ``e2e-evidence ticket=<marker_id>`` marker makes the note
    findable for an idempotent in-place update scoped to THIS MR — replacing the
    former naive ``"## Test Plan" in body`` scan that could match (and clobber) a
    colleague's unrelated comment.
    """
    note_body = f"## {title}\n\n{body}" if body else f"## {title}\n\n_No details provided._"
    if embeds:
        note_body += "\n\n" + "\n\n".join(embeds)
    return f"{note_body}\n\n{render_ticket_marker(ticket_id=marker_id)}"


def posted_as_its_own_authoring_bot(host: CodeHostBackend, post: MrTestPlanPost) -> bool:
    """Whether the posting credential is a declared bot of ours and authored the MR.

    Any unreadable link in that chain (no host evidence for the slug, an unreadable author, a credential that
    cannot name itself) answers ``False``, which keeps the on-behalf approval in force.
    """
    mr_url = pr_web_url_for_repo_slug(post.repo, post.mr_iid)
    if not mr_url:
        return False
    author = guarded_read("the author of the MR", lambda: host.get_pr_author(pr_url=mr_url), neutral="").value
    poster = guarded_read("the posting forge identity", host.current_user, neutral="").value
    declared = {login.casefold() for login in declared_identities_for_url(mr_url)}
    return bool(author) and author.casefold() == poster.casefold() and author.casefold() in declared


def _publish_note(*, gated: bool, target: str, publish: Callable[[], RawAPIDict]) -> RawAPIDict:
    if not gated:
        return publish()
    return require_on_behalf_approval(target=target, action=_MR_ON_BEHALF_ACTION, publish=publish)


def _create_or_update_pr_note(
    host: CodeHostBackend,
    *,
    post: MrTestPlanPost,
    match_id: int | None,
    body: str,
    gated: bool = True,
) -> RawAPIDict:
    """Create a new PR/MR comment or update the existing note through the on-behalf gate.

    The MR-surface twin of ``_create_or_update_note`` (which posts on the
    issue). The consume happens
    atomically with the post: a failed post burns no approval.
    """
    if match_id is not None:
        return _publish_note(
            gated=gated,
            target=post.target,
            publish=lambda: host.update_pr_comment(repo=post.repo, pr_iid=post.mr_iid, comment_id=match_id, body=body),
        )
    return _publish_note(
        gated=gated,
        target=post.target,
        publish=lambda: host.post_pr_comment(repo=post.repo, pr_iid=post.mr_iid, body=body),
    )


def post_mr_test_plan_comment(
    host: CodeHostBackend, post: MrTestPlanPost, *, write_out: Callable[[str], None]
) -> RawAPIDict:
    """Gate + upload + create-or-update the one test-plan note on a PR/MR.

    The one surface a test plan is still posted on (a ticket's own plan is a
    file in the e2e repo). The gates it runs:

    * the non-consuming on-behalf peek fires FIRST — before any host call — so a
        blocked post touches no upload/list/comment API;
    * every uploaded artifact passes the :meth:`verify_upload` existence
        check (:class:`NotePictures`), never a blind ``upload["markdown"]`` that
        could reference a broken upload;
    * the assembled body is run through :func:`check_blocked_body`
        and the scanned forge-write seam (public-repo leak gate + send-proxy);
    * the existing note is matched by THIS MR's hidden idempotency marker (via
        :func:`find_existing_note`), never a naive ``"## Test Plan" in body`` scan
        that could clobber a colleague's comment.

    The overlay's CI project path is a bare slug. Resolve its forge from the
    running clone or declared repository scope when either names it; an
    unresolved slug remains unqualified and the leak gate scans it.
    """
    post, on_behalf = cleared_mr_post(host, post)
    return publish_cleared_mr_post(host, post, on_behalf=on_behalf, write_out=write_out)


def cleared_mr_post(host: CodeHostBackend, post: MrTestPlanPost) -> tuple[MrTestPlanPost, bool]:
    """*post* on its normalised repository and whether it is said on someone's behalf; an unapproved one stops here."""
    repo = project_slug_from_ref(post.repo) or post.repo.strip().strip("/")
    if "/" in repo and repo.split("/", 1)[0] in {"github.com", "gitlab.com"}:
        repo = repo.split("/", 1)[1]
    if "/" not in repo or "://" in repo:
        msg = f"test-plan destination must be owner/repo, got {post.repo!r}"
        raise OutboundBlockedError(msg)
    post = replace(post, repo=repo)
    on_behalf = not posted_as_its_own_authoring_bot(host, post)
    # Peek (non-consuming) so an unapproved post refuses BEFORE any upload or
    # other host side effect; the consume happens atomically with the post below.
    if on_behalf and on_behalf_block_message(post.target, _MR_ON_BEHALF_ACTION):
        raise OnBehalfPostBlockedError(post.target, _MR_ON_BEHALF_ACTION)
    return post, on_behalf


def publish_cleared_mr_post(
    host: CodeHostBackend,
    post: MrTestPlanPost,
    *,
    on_behalf: bool,
    write_out: Callable[[str], None],
    pictures: NotePictures | None = None,
) -> RawAPIDict:
    """Upload, scan and create-or-update the note of a post that :func:`cleared_mr_post` let through."""
    target = post.target
    pictures = pictures or NotePictures(host, post.repo, PullRequestHead(post.repo, ""))
    captures = pictures.captures
    embeds: list[str] = []
    for filepath in post.files:
        embeds.append(pictures.embed(filepath, label=Path(filepath).name))
        write_out(f"  Uploaded: {filepath}")

    marker_id = post.note_key or target
    note_body = render_mr_note_body(title=post.title, body=post.body, embeds=embeds, marker_id=marker_id)
    check_blocked_body(note_body, target)
    # The shared forge-write seam (public-repo leak gate + send-proxy) — same seam the MCP tools use.
    try:
        forge = forge_for_repo_slug(post.repo)
    except MergePreconditionError:
        # Conflicting host declarations do not authorize either forge. The
        # unqualified channel keeps the leak scan active and needs an explicit
        # ``other:<repo>`` destination grant before this post can land.
        forge = ""
    note_body = route_forge_write(
        forge=forge,
        repo=post.repo,
        text=note_body,
        action=_MR_ON_BEHALF_ACTION,
        target=target,
    )

    existing = find_existing_note(host.list_pr_comments(repo=post.repo, pr_iid=post.mr_iid), ticket_id=marker_id)
    match_id = existing.comment_id if existing else None
    ticket = (
        resolve_gated_ticket(slug=post.repo, pr_id=post.mr_iid)
        if captures.embeds or (existing and existing.has_media)
        else None
    )
    if match_id:
        write_out(f"  Updating existing note {match_id}")
        if ticket is not None:
            captures.retire(ticket, note_link(pr_web_url_for_repo_slug(post.repo, post.mr_iid), {"id": match_id}))
    result = _create_or_update_pr_note(host, post=post, match_id=match_id, body=note_body, gated=on_behalf)
    if ticket is not None:
        url = note_link(pr_web_url_for_repo_slug(post.repo, post.mr_iid), result)
        if is_note_link(url):
            captures.record(ticket, url, str(result.get("body", note_body)))
    if not on_behalf:
        return result

    notify_user_on_behalf_post(
        post=PublishedPost(
            target=target,
            action=_MR_ON_BEHALF_ACTION,
            destination=target,
            artifact_url=str(result.get("web_url") or result.get("html_url") or target),
            summary=f"{post.title} on {target}",
        ),
        actor="owner",
    )
    return result
