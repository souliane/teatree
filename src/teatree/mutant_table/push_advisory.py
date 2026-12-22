import logging
from pathlib import Path

from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.mutant_table.change import ChangeError, ChangeSet
from teatree.mutant_table.receipt import Justifications, MutantTable, ReceiptError
from teatree.mutant_table.verdict import listings
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_run import run
from teatree.utils.run import CommandFailedError

MEASURE = "t3 teatree mutant_table measure --expect-sha"
JUSTIFY = "t3 teatree mutant_table justify"
logger = logging.getLogger(__name__)


def is_factory_repo(repo: Path, remote: str = "origin") -> bool:
    configured = run(repo=str(repo), args=["config", "--get", f"remote.{remote}.url"])
    return slug_from_remote(configured or remote) in bot_authored_slugs()


def findings(repo: Path, head: str = "", remote: str = "origin") -> str:
    if not is_factory_repo(repo, remote):
        return ""
    change = ChangeSet.read(repo, head)
    if not change.added:
        return ""
    table = MutantTable.read(repo)
    if table is None or table.head != change.head:
        return (
            f"head {change.head[:8]} adds {len(change.added)} test(s) and has no mutant table; "
            f"run `{MEASURE} {change.head}`."
        )
    justified = Justifications.read(repo).valid_for(change.added)
    listed = listings(table.rows, sorted(change.added), justified=justified)
    if not listed:
        return ""
    lines = [f"head {change.head[:8]} adds tests the mutant table lists:", *(f"  {entry.render()}" for entry in listed)]
    lines.append(
        f"Review each finding; consider merging tests or recording what it pins with "
        f"`{JUSTIFY} <node> --why <reason>`, then re-measure with `{MEASURE} <head>`."
    )
    return "\n".join(lines)


def advisory(repo: Path, head: str = "", remote: str = "origin") -> str:
    try:
        detail = findings(repo, head, remote)
    except (
        AttributeError,
        ChangeError,
        CommandFailedError,
        KeyError,
        OSError,
        ReceiptError,
        SyntaxError,
        TypeError,
        ValueError,
    ) as unreadable:
        detail = f"could not read the change: {unreadable}"
    return f"mutant table advisory (does not block the push): {detail}" if detail else ""


def warn_before_push(*, repo: str, remote: str, branch: str) -> None:
    ref = BranchRef.resolve(repo=repo, branch=branch)
    if ref.unsupported or not local_tip(repo=repo, ref=ref.source):
        return
    if detail := advisory(Path(repo), ref.source, remote):
        logger.warning("%s", detail)
