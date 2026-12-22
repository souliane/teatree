"""The owner's recorded yes to replace one pushed copy of a ticket's work branch: who may use it, what it leaves."""

from teatree.cleanup_proof import live_remote
from teatree.config.branch_namespace import branch_prefix
from teatree.core.models import Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.hooks.gate_escape import REPLACE_BRANCH_GATE
from teatree.utils import git_run
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError

REQUEST = "t3 push --force-with-lease"
_KEPT_REFS = "refs/replaced/"
_ACTOR_LIMIT = 255
_SHOWN_SHA = 12


def subject(ticket: Ticket, replaces: str) -> str:
    """What a yes must be recorded on: this ticket, and the one commit of its pushed branch that goes.

    The commit is abbreviated because a card option shows this address within its 160 characters.
    """
    return f"{ticket.issue_url}#replaces={replaces[:_SHOWN_SHA]}"


def approval(ticket: Ticket, replaces: str) -> OwnerGrant | None:
    """The owner's unused yes that names this gate for *ticket* and the exact commit *replaces*."""
    grant = OwnerGrant.objects.naming(REPLACE_BRANCH_GATE, subject(ticket, replaces))
    used = grant is not None and OwnerGrantUse.objects.filter(grant=grant, gate=REPLACE_BRANCH_GATE).exists()
    return None if used else grant


def server_copy(path: str, branch: str) -> tuple[str, str]:
    """The commit a plain push of *branch* cannot move the remote off, and why the remote could not be read.

    Empty when the remote holds the local tip or one of its ancestors: that push only adds, so it needs no yes.
    """
    live = live_remote.read_live_remote(path)
    if live.failure:
        return "", live.failure
    held = live.heads.get(f"origin/{branch}", "")
    local = f"refs/heads/{branch}"
    if not held or git_run.check(repo=path, args=["merge-base", "--is-ancestor", held, local]):
        return "", ""
    return held, ""


def kept_ref(branch: str, sha: str) -> str:
    return f"{_KEPT_REFS}{branch}/{sha}"


def refusal(ticket: Ticket, *, path: str, branch: str, replaces: str) -> str:
    """Why *branch* is not replaced, or ``""`` once the commit it replaces is kept under a local ref."""
    if not branch.startswith(branch_prefix()):
        return f"only a factory work branch is replaced, and {branch} is not one"
    if approval(ticket, replaces) is None:
        return (
            f"no recorded answer of the owner allows replacing {branch} at {replaces}; ask with a card that "
            f"allows {REPLACE_BRANCH_GATE} on {subject(ticket, replaces)}"
        )
    kept = kept_ref(branch, replaces)
    if (fetched := ForgeGit(path).fetch_here(f"refs/heads/{branch}", kept)).returncode:
        failed = CommandFailedError(fetched.args, fetched.returncode, fetched.stdout, fetched.stderr)
        return f"the pushed copy of {branch} could not be kept before replacing it: {failed}"
    if git_run.run(repo=path, args=["rev-parse", kept]) != replaces:
        git_run.run(repo=path, args=["update-ref", "-d", kept])
        return f"the pushed copy of {branch} moved since it was read at {replaces[:8]}"
    return ""


def pending(ticket: Ticket, *, path: str, branch: str) -> bool:
    """Whether the owner approved replacing what the remote holds *branch* at now, and it has not been done."""
    held, failure = server_copy(path, branch)
    return bool(held) and not failure and approval(ticket, held) is not None


def record(ticket: Ticket, *, branch: str, replaces: str) -> None:
    grant = approval(ticket, replaces)
    if grant is not None:
        OwnerGrantUse.objects.create(
            grant=grant,
            gate=REPLACE_BRANCH_GATE,
            actor=f"replaced {branch} at {replaces}"[:_ACTOR_LIMIT],
            subject=subject(ticket, replaces),
            verified=grant.quote_found,
        )
