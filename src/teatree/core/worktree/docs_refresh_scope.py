import re
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from teatree.core.push.remote_urls import RemoteUrls
from teatree.docs_refresh_batch import DocsRefreshBatch, validate_batch
from teatree.quality.docs_map import Finding, load_map, repository_git
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX, check_refresh_scope, selection_from_batch
from teatree.types import RawAPIDict
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_sync import RemoteReadError, remote_head_shas
from teatree.utils.work_tree import WorkTree, resolve

if TYPE_CHECKING:
    from teatree.core.models import Task


class RefreshForge(Protocol):
    def current_user(self) -> str: ...

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]: ...


def _refresh_head(row: object) -> str | None:
    if not isinstance(row, dict):
        return None
    head = row.get("headRefName") or row.get("source_branch") or row.get("head_branch")
    if isinstance(head, dict):
        head = head.get("ref")
    return head if isinstance(head, str) else None


def refresh_pr_hold(host: RefreshForge | None, *, branch: str | None = None) -> str | None:
    if host is None:
        return "forge backend is unavailable"
    author = host.current_user()
    if not isinstance(author, str) or not author:
        return "forge identity is unreadable"
    rows = host.list_my_prs(author=author)
    if not isinstance(rows, list):
        return "forge returned an unreadable PR list"
    for row in rows:
        head = _refresh_head(row)
        if head is None:
            return "forge returned an unreadable PR row or head branch"
        if head.startswith(DOCS_REFRESH_BRANCH_PREFIX) and head != branch:
            return "another open documentation refresh PR already owns the work"
    return None


def batch_for_task(task: "Task", *, root: Path | None = None) -> DocsRefreshBatch:
    batch = validate_batch((task.ticket.extra or {}).get("docs_refresh_batch"))
    expected = f"docs-refresh://{task.ticket.overlay}/{batch['batch_id']}"
    if task.ticket.issue_url != expected:
        message = "documentation batch does not belong to this ticket"
        raise ValueError(message)
    if root is not None:
        repository = slug_from_remote(repository_git(root, "remote", "get-url", "origin").strip())
        if repository != batch["repository"]:
            message = "documentation batch repository differs from checkout"
            raise ValueError(message)
        repository_git(root, "merge-base", "--is-ancestor", batch["main_sha"], "HEAD")
        current = {page.path: asdict(page) for page in load_map(root).pages}
        for selected in batch["pages"]:
            frozen = dict(selected["map_entry"])
            actual = current.get(selected["path"])
            if actual is None:
                message = "selected documentation page is missing from map"
                raise ValueError(message)
            frozen.pop("reviewed_at")
            actual.pop("reviewed_at")
            actual["covers"] = list(actual["covers"])
            actual["generated"] = list(actual["generated"])
            if frozen != actual or not (root / selected["path"]).is_file():
                message = "documentation batch map selection changed"
                raise ValueError(message)
    return batch


_ABSENT_MODE = "000000"
_REGULAR_MODES = frozenset({"100644", "100755"})


def _changed_entries(worktree: WorkTree, *diff_args: str) -> list[tuple[str, str, str]]:
    fields = worktree.run("diff", *diff_args, "--raw", "--no-renames", "-z").split("\0")
    entries = []
    for header, path in zip(fields[0::2], fields[1::2], strict=False):
        old_mode, new_mode = header.removeprefix(":").split(" ")[:2]
        entries.append((path, old_mode, new_mode))
    return entries


def _snapshots(
    worktree: WorkTree, base: str, target: str, entries: list[tuple[str, str, str]]
) -> tuple[dict[str, str], dict[str, str], list[Finding]]:
    before, after, refused = {}, {}, []
    for path, old_mode, new_mode in entries:
        modes = {old_mode, new_mode} - {_ABSENT_MODE}
        if len(modes) != 1 or not modes <= _REGULAR_MODES:
            refused.append(Finding(path, "scope", "only the content of a regular file may change"))
            continue
        old = None if old_mode == _ABSENT_MODE else worktree.blob(base, path)
        new = None if new_mode == _ABSENT_MODE else worktree.blob(target, path)
        if (old is None and old_mode != _ABSENT_MODE) or (new is None and new_mode != _ABSENT_MODE):
            refused.append(Finding(path, "scope", "changed content cannot be read"))
            continue
        if old is not None:
            before[path] = old
        if new is not None:
            after[path] = new
    return before, after, refused


def check_checkout(root: Path, batch: object) -> list[str]:
    selected, base = selection_from_batch(validate_batch(batch))
    worktree = resolve(root)
    findings = []
    for old, new, diff_args in (("HEAD", "", ("--cached",)), (base, "HEAD", (f"{base}...HEAD",))):
        before, after, refused = _snapshots(worktree, old, new, _changed_entries(worktree, *diff_args))
        checked = check_refresh_scope(before, after, selected, reviewed_base=base)
        findings.extend(str(finding) for finding in (*refused, *checked))
    return findings


def verify_live_main(root: Path, base: str) -> None:
    urls = RemoteUrls.read(repo=str(root), remote="origin")
    target = urls.push if urls.push and urls.push != urls.fetch else "origin"
    try:
        observed = remote_head_shas(str(root), ["main"], remote=target).get("main", "")
    except RemoteReadError as exc:
        message = "current remote main is unreadable"
        raise ValueError(message) from exc
    if re.fullmatch(r"[0-9a-f]{40}", observed) is None:
        message = "current remote main is unreadable"
        raise ValueError(message)
    try:
        repository_git(root, "merge-base", "--is-ancestor", base, observed)
    except ValueError as exc:
        message = "frozen documentation base is not a readable ancestor of current remote main"
        raise ValueError(message) from exc
