from pathlib import Path

import httpx
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import DatabaseError

from teatree.core.models import Task, Worktree
from teatree.core.worktree.docs_refresh_scope import (
    RefreshForge,
    batch_for_task,
    check_checkout,
    refresh_pr_hold,
    verify_live_main,
)
from teatree.docs_refresh_batch import DocsRefreshBatch
from teatree.quality.docs_map import repository_git
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from teatree.utils import git
from teatree.utils.run import CommandFailedError, TimeoutExpired
from teatree.utils.work_tree import WorkTreeError


def batch_for_checkout(root: Path) -> DocsRefreshBatch:
    worktree = Worktree.objects.select_related("ticket").get(extra__worktree_path=str(root.resolve()))
    tasks = worktree.ticket.tasks.filter(phase="docs_refresh")
    active = tasks.filter(status__in=Task.Status.active())
    task = active.get() if active.exists() else tasks.filter(status=Task.Status.COMPLETED).latest("pk")
    batch = batch_for_task(task, root=root)
    expected = DOCS_REFRESH_BRANCH_PREFIX + batch["batch_id"]
    if worktree.branch != expected or git.current_branch(repo=str(root)) != expected:
        message = "refresh branch differs from the registered task batch"
        raise ValueError(message)
    repository_git(root, "merge-base", "--is-ancestor", batch["main_sha"], "origin/main")
    return batch


def publication_refusal(root: Path, branch: str, *, host: RefreshForge | None = None) -> str | None:
    if not branch.startswith(DOCS_REFRESH_BRANCH_PREFIX):
        return None
    try:
        batch = batch_for_checkout(root)
        if DOCS_REFRESH_BRANCH_PREFIX + batch["batch_id"] != branch:
            return "Documentation refresh held: publication branch differs from the batch"
        findings = check_checkout(root, batch)
        if not findings:
            if held := refresh_pr_hold(host, branch=branch):
                return f"Documentation refresh held: {held}"
            verify_live_main(root, batch["main_sha"])
    except (
        OSError,
        ValueError,
        TypeError,
        ObjectDoesNotExist,
        MultipleObjectsReturned,
        DatabaseError,
        CommandFailedError,
        WorkTreeError,
        RuntimeError,
        httpx.HTTPError,
        TimeoutExpired,
    ) as exc:
        return f"Documentation refresh held: {exc}"
    return "Documentation refresh held: " + "; ".join(findings) if findings else None
