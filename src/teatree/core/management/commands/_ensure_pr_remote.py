"""``pr ensure-remote-pr``: the PR for a branch that exists on the forge only.

The worker that runs ``ensure-pr`` holds a checkout of the repos its overlay manages and of no
other, so a branch pushed from elsewhere has no local ref to classify. Every question the local
route asks of git is asked of the forge here, and the create itself is the one in ``_ensure_pr``.
"""

from dataclasses import dataclass

from teatree.core.authoring_credential import unapprovable_author_refusal, unresolvable_author_refusal_for_remote
from teatree.core.backend_protocols import CodeHostBackend, PullRequestSpec
from teatree.core.backend_registry import get_backend_provider
from teatree.core.forge_pr_probe import read_open_pr_url, record_pr_authoring_check
from teatree.core.management.commands._ensure_pr import create_verified_pr
from teatree.core.management.commands._ensure_pr_result import PR_UNKNOWN_DEFERRAL, EnsurePrResult
from teatree.core.management.commands._pr_control_db import unreachable_control_db_reason
from teatree.core.merge.approval_wait import waiting_for
from teatree.core.merge.pr_assignee import overlay_pr_labels, pr_reviewers_for_remote, resolve_pr_assignee
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.mr_metadata import auto_created_description
from teatree.core.review.mr_text import MrTextRefusedError, checked_text, given_text
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils import git_remote
from teatree.utils.stdin_text import STDIN, is_stdin, read_stdin

_NEEDS_PROJECT_BRANCH_AND_TITLE = (
    "--project, --branch and --title are all required: a branch with no local checkout has no commit to read them from"
)
PUSHED_BRANCH_ROUTE = (
    "A branch already pushed to the forge has no checkout to read: run `pr ensure-remote-pr "
    "--project <group/project> --branch <branch> --title <title>` on the host that holds the forge writer."
)
_DESCRIPTION_FROM_STDIN_ONLY = (
    f"--description-file takes {STDIN!r} only: the description is read from stdin, never from a path on this machine"
)


@dataclass(frozen=True, slots=True)
class RemotePrText:
    title: str
    description_file: str = ""
    draft: bool = False

    def body(self, branch: str) -> str:
        if is_stdin(self.description_file):
            return read_stdin()
        return auto_created_description(self.title, "", branch=branch)


def _project_remote(project: str, overlay: OverlayBase) -> str:
    """*project* as a remote URL; a bare project path is on the overlay's GitLab host."""
    if "://" in project or project.startswith("git@"):
        return project
    return f"https://{git_remote.host_from_remote(overlay.config.gitlab_url)}/{project.strip('/')}.git"


def _request_refusal(project: str, branch: str, text: RemotePrText) -> EnsurePrResult | None:
    if not (project and branch and text.title):
        return EnsurePrResult(error=_NEEDS_PROJECT_BRANCH_AND_TITLE, branch=branch)
    if text.description_file not in {"", STDIN}:
        return EnsurePrResult(error=_DESCRIPTION_FROM_STDIN_ONLY, branch=branch)
    if (unreachable := unreachable_control_db_reason()) is not None:
        return EnsurePrResult(skipped=unreachable, branch=branch)
    return None


def _authoring_host(overlay: OverlayBase, remote: str) -> CodeHostBackend | str:
    """The host *remote*'s PRs are authored through, or the named reason there is none."""
    host = get_backend_provider().get_code_host_for_url(overlay, remote)
    if host is None:
        named = unresolvable_author_refusal_for_remote(remote, overlay_config=overlay.config)
        return named or f"no code host credential configured for {remote}"
    return unapprovable_author_refusal(host, remote) or host


def _settled_on_forge(host: CodeHostBackend, slug: str, branch: str, *, remote: str) -> EnsurePrResult | None:
    """The answer the forge already carries for *branch*, or ``None`` when a PR must be created."""
    open_url = read_open_pr_url(host, repo=slug, branch=branch, remote=remote)
    if open_url is None:
        return EnsurePrResult(error=PR_UNKNOWN_DEFERRAL, branch=branch)
    if open_url:
        return _awaiting(host, EnsurePrResult(skipped="open PR exists", branch=branch, url=open_url))
    if branch not in host.list_unshipped_branches(repo=slug, prefix=branch):
        return EnsurePrResult(skipped=f"branch {branch!r} is not on {slug}, or is already merged", branch=branch)
    return None


def _awaiting(host: CodeHostBackend, result: EnsurePrResult) -> EnsurePrResult:
    if url := result.get("url"):
        result["waiting_for"] = waiting_for(host, url)
    return result


def _validated_description(overlay: OverlayBase, slug: str, branch: str, text: RemotePrText) -> tuple[str, str]:
    """``(description, refusal)``: the body as it would be stored, and why it may not be."""
    given = given_text(overlay, title=text.title, description=text.body(branch))
    try:
        checked_text(given, overlay, repo=slug)
    except MrTextRefusedError as refused:
        return given.description, str(refused)
    return given.description, ""


def ensure_remote_pr(
    project: str, branch: str, text: RemotePrText, *, overlay: OverlayBase | None = None
) -> EnsurePrResult:
    """Open the PR for *branch* on *project*, or return the one already open.

    A caller that knows whose work it is passes that *overlay*; only the CLI means the active one.
    """
    if (refused := _request_refusal(project, branch, text)) is not None:
        return refused
    overlay = overlay or get_overlay()
    remote = _project_remote(project, overlay)
    slug = git_remote.slug_from_remote(remote)
    host = _authoring_host(overlay, remote)
    record_pr_authoring_check(remote, ready=not isinstance(host, str))
    if isinstance(host, str):
        return EnsurePrResult(error=host, branch=branch)
    if (settled := _settled_on_forge(host, slug, branch, remote=remote)) is not None:
        return settled
    description, refusal = _validated_description(overlay, slug, branch, text)
    if refusal:
        return EnsurePrResult(error=refusal, branch=branch)
    spec = PullRequestSpec(
        repo=slug,
        branch=branch,
        title=text.title,
        description=description,
        labels=overlay_pr_labels(overlay),
        assignee=resolve_pr_assignee(host, repo=slug),
        reviewers=pr_reviewers_for_remote(overlay, remote),
        draft=text.draft,
    )
    try:
        return _awaiting(host, create_verified_pr(host, spec, remote=remote))
    except OutboundBlockedError as refusal:
        return EnsurePrResult(error=str(refusal), branch=branch)
