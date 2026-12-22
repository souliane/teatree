"""Engines for the ``workspace emit`` + ``workspace salvage`` commands.

The CLI methods on :class:`Command` stay thin wrappers (Django: views coordinate
only); the structured-EMIT rendering and the capture-verify-delete salvage
orchestration live here.
"""

import json
from collections.abc import Callable
from pathlib import Path

from teatree.core.backend_factory import code_host_for_repo_from_overlay
from teatree.core.backend_protocols import PullRequestSpec
from teatree.core.cleanup.cleanup_salvage import SalvageRequest, default_salvage_hooks, salvage_item
from teatree.core.management.commands._ensure_pr import create_verified_pr
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.mr_text import TextRequest, salvage_text
from teatree.core.worktree.orphan_emit import collect_orphan_emit_records
from teatree.core.worktree.worktree_done import collect_emit_records
from teatree.utils import git, git_remote


def emit_records_json(workspace: Path, report: Callable[[str], object] | None = None) -> str:
    """Render the JSON array of NOT-auto-deleted records the judgment skill consumes.

    Two source sets, one handoff: the ``Worktree`` ledger, plus the work-bearing checkouts
    no row tracks — without which a dispatched agent's uncommitted work reached no
    surface at all.
    """
    collected = [*collect_emit_records(workspace, report), *collect_orphan_emit_records(workspace)]
    return json.dumps([record.to_dict() for record in collected], indent=2)


def open_salvage_mr(repo: str, branch: str, target: str) -> str:
    """Open the salvage MR through the one verified creator, with the text of the branch's whole change.

    ``""`` when no code host is configured or the creator refuses or cannot confirm the MR.
    Raises :class:`~teatree.core.backend_protocols.BackendResolutionError` for a repo on any other forge.
    """
    host = code_host_for_repo_from_overlay(repo)
    if host is None:
        return ""
    remote = git.run(repo=repo, args=["remote", "get-url", "origin"]).strip()
    text = salvage_text(TextRequest(repo, branch, None, get_overlay(), close_ticket=False), target)
    spec = PullRequestSpec(
        repo=git_remote.slug_from_remote(remote),
        branch=branch,
        title=text.title,
        description=text.description,
        target_branch=target.removeprefix("origin/"),
    )
    return create_verified_pr(host, spec, remote=remote).get("url", "")


def run_salvage(source_ref: str, *, salvage_branch: str, target: str) -> str:
    """Capture ``source_ref``'s unique content to a PR, verify, then delete the branch.

    Operates on the current repo (cwd). Fail-safe: the source branch is deleted
    ONLY after the forge confirms the PR (see :func:`salvage_item`). Returns the
    one-line outcome the CLI prints.
    """
    repo = git.run(repo=str(Path.cwd()), args=["rev-parse", "--show-toplevel"]) or str(Path.cwd())
    branch = salvage_branch or f"salvage/{source_ref}"
    hooks = default_salvage_hooks(
        source_branch=source_ref,
        delete=lambda: [] if git.branch_delete(repo, source_ref) else [f"git branch -D {source_ref} failed"],
        open_pr=open_salvage_mr,
    )
    result = salvage_item(
        SalvageRequest(
            repo=repo,
            source_ref=source_ref,
            salvage_branch=branch,
            target=target,
        ),
        hooks,
    )
    return (
        f"salvaged={result.salvaged} deleted={result.deleted} "
        f"branch={result.salvage_branch} pr={result.pr_url or '-'}"
        + (f" errors={'; '.join(result.errors)}" if result.errors else "")
    )
