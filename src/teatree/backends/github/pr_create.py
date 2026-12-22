"""GitHub PR creation over REST, adopting a PR another actor already opened for the branch."""

import logging
from typing import cast

from teatree.backends.github.api import api_get, api_write
from teatree.backends.github.default_branch import default_branch_of
from teatree.backends.github.pr_reads import pr_ref, pr_url_for_branch
from teatree.core.backend_protocols import PullRequestSpec
from teatree.core.review.mr_metadata import lacks_rationale
from teatree.core.verify_by_reread import verify_by_reread
from teatree.types import RawAPIDict
from teatree.utils import git
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

_ALREADY_OPEN = "A pull request already exists"


def create_pr(spec: PullRequestSpec, *, token: str) -> RawAPIDict:
    """Open a PR for *spec*; the push gate may have opened one first, which is a race to adopt, not a conflict."""
    slug = git.remote_slug(repo=spec.repo)
    base = spec.target_branch or default_branch_of(slug, token=token)
    if not base:
        raise CommandFailedError(["GET", f"repos/{slug}"], 1, "", f"GitHub {slug} has no readable default branch")
    payload: RawAPIDict = {"title": spec.title, "head": spec.branch, "base": base, "body": spec.description}
    if spec.draft:
        payload["draft"] = True
    try:
        created = api_write(f"repos/{slug}/pulls", payload, method="POST", token=token)
    except CommandFailedError as exc:
        return _adopt_existing_pr_or_reraise(exc, spec, token=token)
    pull = cast("RawAPIDict", created) if isinstance(created, dict) else {}
    url, number = pull.get("html_url"), pull.get("number")
    if not isinstance(url, str) or not url.startswith("https://") or not isinstance(number, int):
        raise CommandFailedError(["POST", f"repos/{slug}/pulls"], 1, "", f"GitHub created no pull request: {pull!r}")
    if spec.labels:
        api_write(f"repos/{slug}/issues/{number}/labels", {"labels": spec.labels}, method="POST", token=token)
    if spec.assignee:
        api_write(f"repos/{slug}/issues/{number}/assignees", {"assignees": [spec.assignee]}, method="POST", token=token)
    return {"web_url": url}


def _adopt_existing_pr_or_reraise(exc: CommandFailedError, spec: PullRequestSpec, *, token: str) -> RawAPIDict:
    """Only the exact "already exists" answer, confirmed by an open PR found for the branch, is adopted."""
    if _ALREADY_OPEN not in exc.stderr:
        raise exc
    url = pr_url_for_branch(repo=spec.repo, branch=spec.branch, token=token)
    if not url:
        raise exc
    _adopt_body(url, spec, token=token)
    return {"web_url": url}


def _adopt_body(url: str, spec: PullRequestSpec, *, token: str) -> None:
    """Replace only the push gate's placeholder body; an unreadable body is left alone, never overwritten blind."""
    current = _read_pr_body(url, token=token)
    if current is None:
        logger.warning("adopted PR %s: body unreadable, leaving whatever is there", url)
        return
    if not lacks_rationale(current):
        return
    _write_pr_body(url, spec.description, token=token)
    outcome = verify_by_reread(
        label=f"pr-body {url}", reread=lambda: _body_changed(url, current, spec.description, token=token)
    )
    if not outcome.confirmed:
        raise CommandFailedError(
            ["PATCH", url],
            1,
            "",
            f"adopted PR {url} still carries the auto-created placeholder body; the ship's description never landed "
            f"({outcome.reason}). Write it before shipping.",
        )


def _body_changed(url: str, previous: str, intended: str, *, token: str) -> bool:
    """The placeholder is gone, or the body already reads as intended (a landed no-op)."""
    now = _read_pr_body(url, token=token)
    return now is not None and (now.strip() != previous.strip() or now.strip() == intended.strip())


def _read_pr_body(url: str, *, token: str) -> str | None:
    if (ref := pr_ref(url)) is None:
        return None
    try:
        pull = api_get(f"repos/{ref[0]}/pulls/{ref[1]}", token=token)
    except CommandFailedError:
        return None
    if not isinstance(pull, dict):
        return None
    body = pull.get("body")
    return "" if body is None else body if isinstance(body, str) else None


def _write_pr_body(url: str, description: str, *, token: str) -> None:
    """A failed write surfaces through the caller's re-read."""
    if (ref := pr_ref(url)) is None:
        return
    try:
        api_write(f"repos/{ref[0]}/pulls/{ref[1]}", {"body": description}, method="PATCH", token=token)
    except CommandFailedError as exc:
        logger.warning("adopted PR %s: body write failed: %s", url, exc)
