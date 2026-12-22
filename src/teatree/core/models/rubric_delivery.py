"""The repository and Git tree entries an independent criterion grade covers."""

from hashlib import sha256
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, TypedDict

from teatree.git_sha import is_full_git_sha
from teatree.hooks.remote_address import network_address
from teatree.utils.git_remote_ops import remote_url
from teatree.utils.git_run import replace_free_runner

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


class CriterionDelivery(TypedDict):
    reviewed: str
    dependencies: list[str]
    signature: str
    text_hash: str


def repository_key(address: str) -> str:
    remote = network_address(address)
    return f"https://{remote.slug}".casefold() if remote and "/" in remote.path else ""


def tree_signature(checkout: str, head: str, paths: list[str]) -> str:
    if not is_full_git_sha(head):
        return ""
    run = replace_free_runner(checkout)
    if not paths:
        status, tree = run("rev-parse", "--verify", f"{head}^{{tree}}")
        return tree.strip() if not status else ""
    if any(not valid_dependency(path) for path in paths):
        return ""
    status, entries = run("--literal-pathspecs", "ls-tree", "-z", "--full-tree", head, "--", *paths)
    listed = {entry.partition("\t")[2] for entry in entries.split("\0") if entry}
    return sha256(entries.encode()).hexdigest() if not status and listed == set(paths) else ""


def valid_dependency(path: object) -> bool:
    return (
        isinstance(path, str)
        and bool(path)
        and "\0" not in path
        and str(PurePosixPath(path)) == path
        and (not path.startswith("/") and path != "." and ".." not in PurePosixPath(path).parts)
    )


def delivery_at(ticket: "Ticket", repository: str, head: str, paths: list[str], text_hash: str) -> CriterionDelivery:
    for tree in ticket.worktrees.all():
        if (
            tree.claims_a_path
            and repository_key(remote_url(tree.checkout_path)) == repository
            and (signature := tree_signature(tree.checkout_path, head, paths))
        ):
            break
    else:
        signature = ""
    return CriterionDelivery(reviewed=head, dependencies=paths, signature=signature, text_hash=text_hash)
