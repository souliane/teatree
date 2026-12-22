"""Keep what the checkout of a run that ended holds, while the run still holds it: a rescue ref, and the branch push."""

import logging
import re
from pathlib import Path

from teatree.core import stop_snapshot
from teatree.core.cleanup.unshipped_work import MAX_IGNORED_PATCH_BYTES
from teatree.core.forge_push_refs import BranchRef
from teatree.core.modelkit import checkout_tree
from teatree.core.models import Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.worktree_occupancy import task_holder_id
from teatree.forge_writer.rules.push_arguments import wip_refs
from teatree.started_tickets import phases, push_job, stranded
from teatree.utils import git_run
from teatree.utils.run import CommandFailedError, redact_secrets
from teatree.visibility import stealth

logger = logging.getLogger(__name__)

QUEUED = "queued the push of"


_FILE_MODES = frozenset({"100644", "100755"})
_REPLACED_BYTE = "\ufffd"
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _text(path: str, blob: str) -> str:
    return git_run.run_strict_verbatim(repo=path, args=["cat-file", "blob", blob])


def _flagged(lines: list[str]) -> set[int]:
    """The lines the detector rewrites, read over the whole text: a match may need a neighbouring line."""
    after = redact_secrets("\n".join(lines)).split("\n")
    if len(after) != len(lines):
        return set(range(len(lines)))
    return {index for index, (line, kept) in enumerate(zip(lines, after, strict=True)) if line != kept}


def _where_it_stood(path: str, blob_before: str, blob: str, indexes: set[int]) -> dict[int, int]:
    """Where each line of *indexes* stood in the earlier blob; a line the change adds or rewrites is left out."""
    changed = git_run.read_only_diff("--text", "-U0", blob_before, blob)
    patch = git_run.run_strict_verbatim(repo=path, args=changed)
    hunks = [(int(removed or 1), int(start), int(added or 1)) for removed, start, added in _HUNK_HEADER.findall(patch)]
    stood: dict[int, int] = {}
    for index in indexes:
        number = index + 1
        if not any(start <= number < start + added for _, start, added in hunks):
            earlier = (removed - added for removed, start, added in hunks if number >= start + max(added, 1))
            stood[index] = index + sum(earlier)
    return stood


def _adds_no_flagged_line(path: str, blob_before: str, blob: str, content: str) -> bool:
    """Whether every line the detector flags in *content* is a line the earlier blob held, flagged there as well."""
    lines = content.split("\n")
    flagged = _flagged(lines)
    if not flagged:
        return True
    lines_before = _text(path, blob_before).split("\n")
    flagged_before = _flagged(lines_before)
    stood = _where_it_stood(path, blob_before, blob, flagged)
    return all(
        index in stood and stood[index] in flagged_before and lines_before[stood[index]] == lines[index]
        for index in flagged
    )


def _passes_the_content_check(path: str, entry: list[str]) -> bool:
    mode_before, mode, blob_before, blob = entry[0].removeprefix(":"), entry[1], entry[2], entry[3]
    if mode not in _FILE_MODES:
        return False
    if int(git_run.run_strict(repo=path, args=["cat-file", "-s", blob])) > MAX_IGNORED_PATCH_BYTES:
        return False
    content = _text(path, blob)
    # The run helper replaces a byte it cannot decode, so the replacement character marks a blob that is not text.
    if _REPLACED_BYTE in content:
        msg = f"blob {blob} does not decode as text"
        raise ValueError(msg)
    if "\0" in content:
        return False
    if mode_before not in _FILE_MODES:
        return redact_secrets(content) == content
    return _adds_no_flagged_line(path, blob_before, blob, content)


def _on_the_remote(path: str, sha: str, reading: stranded.Unpushed | None) -> str:
    """The newest first-parent ancestor of *sha* a remote holds, or the empty tree when it has none."""
    if reading is None:
        return sha
    unpushed = tuple(commit.split()[0] for commit in reading.commits)
    chain = git_run.run_strict(
        repo=path, args=["rev-list", "--first-parent", f"--max-count={len(unpushed) + 1}", sha]
    ).split()
    held = [commit for commit in chain if not commit.startswith(unpushed)]
    return held[0] if held else git_run.run_strict(repo=path, args=["hash-object", "-t", "tree", "/dev/null"])


def _may_leave_the_clone(
    path: str, sha: str, kept: str, reading: stranded.Unpushed | stranded.Unreadable | None
) -> bool:
    """Whether every file *kept* changes from what a remote holds is bounded text that adds no flagged line.

    Each blob is read by the id the listing gives: no path is resolved, and no attribute or diff driver reshapes it.
    """
    if isinstance(reading, stranded.Unreadable):
        logger.warning("What the remote of %s holds could not be read, so %s is compared with nothing", path, kept[:12])
        return False
    try:
        listing = ["diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=d"]
        listing += [_on_the_remote(path, sha, reading), kept]
        records = git_run.run_strict_verbatim(repo=path, args=listing).split("\0")[::2]
        return all(_passes_the_content_check(path, record.split()) for record in records if record)
    except (CommandFailedError, OSError, ValueError, IndexError):
        logger.warning("The files %s adds in %s could not all be read as text", kept[:12], path, exc_info=True)
        return False


def _kept(row: Worktree, task: Task, *, publish: bool) -> tuple[str, list[push_job.Request]]:
    """The ref keeping the checkout's tracked and non-ignored files, and the pushes of it and of the branch."""
    path, branch = row.worktree_path, row.branch
    if not (path and branch and Path(path).is_dir()):
        return "", []
    checkout = stranded.Checkout(Path(path), branch)
    sha = checkout.head
    if not sha or BranchRef.resolve(repo=path, branch="HEAD").name != branch:
        return "", []
    reading = checkout.reading()
    kept = sha
    if git_run.run_strict(repo=path, args=["status", "--porcelain"]):
        earlier = git_run.run(
            repo=path, args=["for-each-ref", "--format=%(objectname)", f"{wip_refs()}{task.ticket_id}-t{task.pk}-*"]
        ).split()
        message = f"work in progress of task {task.pk}"
        snapshot = stop_snapshot.working_tree_commit(Path(path), sha, message=message, reusing=earlier)
        if not snapshot:
            logger.warning("Task %s: the uncommitted work of %s could not be turned into a commit", task.pk, path)
        kept = snapshot or sha
    if kept == sha and reading is None:
        return "", []
    rescue = BranchRef.resolve(repo=path, branch=f"{wip_refs()}{task.ticket_id}-t{task.pk}-{kept[:12]}")
    git_run.run_strict(repo=path, args=["update-ref", rescue.qualified, kept])
    requests: list[push_job.Request] = []
    if stealth():
        logger.info("Task %s: %s stays in the clone, a stealth instance pushes only commits", task.pk, rescue.name)
    elif _may_leave_the_clone(path, sha, kept, reading):
        requests.append(push_job.Request(path=path, branch=rescue.name, sha=kept, kept_for=task.pk))
    else:
        logger.warning("Task %s: %s stays in the clone, its files did not pass the content check", task.pk, rescue.name)
    if publish:
        requests.append(push_job.Request(path=path, branch=branch, sha=sha, holder=task_holder_id(task)))
    return rescue.qualified, requests


def set_aside_leftovers(path: str, ticket_pk: int) -> bool:
    """Take *path* back to its commit when a rescue ref of the ticket holds exactly what it has uncommitted."""
    repo = Path(path)
    head = git_run.run_strict(repo=path, args=["rev-parse", "HEAD"])
    tree = checkout_tree.working_tree(repo, head)
    kept = git_run.run(repo=path, args=["for-each-ref", "--format=%(tree)", f"{wip_refs()}{ticket_pk}-*"]).split()
    untracked = git_run.run_strict_verbatim(repo=path, args=["ls-files", "-z", "--others", "--exclude-standard"])
    # A local settings file is in no snapshot, so a checkout holding one keeps everything as it is.
    if tree not in kept or set(checkout_tree.carried_untracked(repo)) != {
        name for name in untracked.split("\0") if name
    }:
        return False
    listing = git_run.read_only_diff("--name-only", "--no-renames", "-z", head, tree)
    changed = [name for name in git_run.run_strict_verbatim(repo=path, args=listing).split("\0") if name]
    git_run.run_strict(repo=path, args=["--literal-pathspecs", "add", "-A", "--", *changed])
    restore = ["--literal-pathspecs", "restore", "--source=HEAD", "--staged", "--worktree", "--", *changed]
    git_run.run_strict(repo=path, args=restore)
    logger.info("Ticket %s: the uncommitted files of %s are kept on its rescue ref and set aside", ticket_pk, path)
    return True


def keep(task: Task, *, attempt: TaskAttempt | None) -> str:
    """Queue the push of the task's checkouts; the push job itself skips a branch the remote already holds."""
    ticket = Ticket.objects.get(pk=task.ticket_id)
    if ticket.role != Ticket.Role.AUTHOR:
        return f"kept nothing: the checkout of a {ticket.role} ticket is not kept from here"
    if (busy := push_job.push_in_flight(ticket.pk)) is not None:
        return f"kept nothing: push job {busy.id[:8]} of this ticket is queued or running and holds its reservation"
    # An in-review ticket's merge request head moves only through the stranded drain, never from here.
    publish = ticket.state in phases.STATE_PHASE
    kept = [_kept(row, task, publish=publish) for row in ticket.worktrees.order_by("pk")]
    if attempt is not None and (refs := " ".join(ref for ref, _ in kept if ref)):
        TaskAttempt.objects.filter(pk=attempt.pk).update(kept_ref=refs)
    requests = [request for _, queued in kept for request in queued]
    if not requests:
        return "kept nothing: no checkout on a factory branch holds work to push"
    job = push_job.queue_interrupted(ticket.pk, requests)
    branches = ", ".join(f"{request['branch']} at {request['sha'][:8]}" for request in requests)
    logger.info("Task %s ended; queued the push of %s (job %s)", task.pk, branches, job[:8])
    return f"{QUEUED} {branches} (job {job[:8]})"
