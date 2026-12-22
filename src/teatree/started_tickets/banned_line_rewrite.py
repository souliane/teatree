"""The factory removes a banned line from its own unmerged branch: the messages are rewritten, the trees are kept.

A branch qualifies when the factory made it for this ticket (``<prefix><number>-<name>``), it is not the repository's
default branch, the ticket has not finished, the forge shows no merged merge request of it, and every commit it adds
over the default branch is the factory's own. The remote may hold only commits the branch still holds, or the copy kept
under ``refs/replaced/`` by an earlier rewrite: the push then replaces exactly that remote commit, with a lease.
"""

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from django.utils import timezone

from teatree.cleanup_proof import live_remote
from teatree.core.models import Ticket, Worktree
from teatree.core.push.commit_trailers import banned_trailer_refusal, without_banned_lines
from teatree.core.push.factory_commit_identity import rewrite_own_messages
from teatree.forge_client import forge_merged_lookup
from teatree.started_tickets import branch_replacement
from teatree.started_tickets.factory_branch import parse_factory_branch
from teatree.utils import git_run
from teatree.utils.git import remote_url
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError

REWRITES_KEY = "factory_banned_line_rewrites"


@dataclass(frozen=True, slots=True)
class Rewritten:
    """The tip to push once no message carries a banned line (``""``: as it is) and the remote commit it replaces."""

    sha: str = ""
    replaces: str = ""
    refusal: str = ""


@dataclass(frozen=True, slots=True)
class _Branch:
    path: str
    name: str
    base: str
    tip: str
    held: str

    @property
    def ref(self) -> str:
        return f"refs/heads/{self.name}"

    def holds(self, sha: str, *, tip: str = "") -> bool:
        return git_run.check(repo=self.path, args=["merge-base", "--is-ancestor", sha, tip or self.tip])

    @property
    def replacing(self) -> bool:
        return bool(self.held) and not self.holds(self.held)

    @property
    def kept(self) -> bool:
        kept = branch_replacement.kept_ref(self.name, self.held)
        return git_run.run(repo=self.path, args=["rev-parse", "--verify", "--quiet", kept]) == self.held


def _read(path: str, name: str) -> _Branch | str:
    live = live_remote.read_live_remote(path)
    if live.failure:
        return f"the remote of {name} could not be read: {live.failure}"
    if not (default := default_branch_or_empty(path)):
        return f"the default branch of {path} cannot be read"
    base = f"origin/{default}"
    if name == base.removeprefix("origin/"):
        return f"{name} is the default branch, which is never rewritten"
    tip = git_run.run(repo=path, args=["rev-parse", f"refs/heads/{name}"])
    return _Branch(path, name, base, tip, live.heads.get(f"origin/{name}", ""))


def _not_its_own(ticket: Ticket, branch: _Branch) -> str:
    """Why *branch* is not the factory's own unmerged branch of *ticket*, ``""`` when it is."""
    if parse_factory_branch(branch.name) is None:
        return f"{branch.name} is not a branch the factory made for a ticket of its own"
    if not Worktree.objects.filter(ticket=ticket, branch=branch.name).exists():
        return f"{branch.name} is not a branch of ticket {ticket.pk}"
    if ticket.state in Ticket.finished_states():
        return f"ticket {ticket.pk} has finished, so its branch is never rewritten"
    merged = forge_merged_lookup.read_merged_request(branch.path, branch.name)
    if merged.failure:
        return merged.failure
    if merged.row is not None:
        return f"{branch.name} has a merged merge request, so it is never rewritten"
    return ""


def _keep(branch: _Branch) -> str:
    """Keep the remote copy under a local ref before anything is rewritten, so the push can replace exactly it."""
    kept = branch_replacement.kept_ref(branch.name, branch.held)
    if (fetched := ForgeGit(branch.path).fetch_here(branch.ref, kept)).returncode:
        failed = CommandFailedError(fetched.args, fetched.returncode, fetched.stdout, fetched.stderr)
        return f"the pushed copy of {branch.name} could not be kept before replacing it: {failed}"
    if not branch.kept:
        git_run.run(repo=branch.path, args=["update-ref", "-d", kept])
        return f"the remote of {branch.name} moved since it was read at {branch.held[:8]}"
    return ""


def _remove(branch: _Branch, url: str, *, pending: bool) -> str:
    """Rewrite the branch's messages, the remote copy kept first unless an earlier rewrite already kept it."""
    if branch.held and not pending and (refusal := _keep(branch)):
        return refusal
    edit = partial(without_banned_lines, remote_url=url)
    return rewrite_own_messages(branch.path, ref=branch.ref, base=branch.base, edit=edit).refusal


def _refusal(ticket: Ticket, branch: _Branch, *, pending: bool) -> str:
    if branch.replacing and not pending:
        return f"the remote of {branch.name} holds {branch.held[:8]}, a commit the branch does not hold"
    return _not_its_own(ticket, branch)


def rewritten(ticket: Ticket, *, path: str, name: str) -> Rewritten:
    """What the push of *ticket*'s branch *name* sends once the banned lines of the factory's own commits are gone."""
    branch = _read(path, name)
    if isinstance(branch, str):
        return Rewritten(refusal=branch)
    url = remote_url(path)
    carries = bool(banned_trailer_refusal(Path(path), tip=branch.tip, held_tips=[branch.base], remote_url=url))
    pending = branch.replacing and branch.kept
    if not carries and not pending:
        return Rewritten()
    if refusal := _refusal(ticket, branch, pending=pending) or (
        _remove(branch, url, pending=pending) if carries else ""
    ):
        return Rewritten(refusal=refusal)
    new_tip = git_run.run(repo=path, args=["rev-parse", branch.ref])
    if not branch.held or branch.holds(branch.held, tip=new_tip):
        return Rewritten(sha=new_tip)
    if not pending:
        entry = {"branch": name, "replaces": branch.held, "with": new_tip, "at": timezone.now().isoformat()}
        ticket.merge_extra(append_to_lists={REWRITES_KEY: [entry]})
    return Rewritten(sha=new_tip, replaces=branch.held)
