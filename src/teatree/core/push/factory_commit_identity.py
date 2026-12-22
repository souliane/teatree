"""The one place a factory run's git identity is read, exported and enforced.

An instance whose database stores ``factory_commit_identity`` ("Name <email>") authors AND commits as it: boot exports
:func:`identity_env` to every process it starts, a process that commits adopts it with :func:`adopt_factory_identity`,
and the ship step calls :func:`ship_as_factory`: it re-signs the committer of a commit a factory run wrote and refuses a
new commit a person wrote, which is never rewritten. :func:`rewrite_own_messages` edits the messages of a range only
when every commit of it is the factory's own. An instance that declares none leaves git alone, except that a push to a
GitHub repository not proven private never adds a commit whose author or committer address is not a GitHub noreply one.
A push into the instance's own forge namespace adds only commits :func:`own_namespace_signer` signs.
"""

import os
import re
import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, override

from teatree.config.override_reader import load_global_rows
from teatree.core.gates.privacy_gate import remote_is_proven_private
from teatree.core.push.identity_env_names import IDENTITY_ENV_NAMES
from teatree.deployment_mode import CommitAccount, commit_account
from teatree.hooks.bot_push_gate import CommitSigner
from teatree.hooks.commit_objects import NOREPLY_DOMAIN, new_commits
from teatree.utils.django_bootstrap import django_is_ready, ensure_django
from teatree.utils.env import environ
from teatree.utils.forge import forge_from_remote
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked

SETTING_KEY = "factory_commit_identity"
_UNREAD = f"the {SETTING_KEY} setting could not be read from the database"
_DECLARATION = re.compile(r"^(?P<name>[^<>]+?)\s*<(?P<email>[^<>@\s]+@[^<>\s]+)>$")


class FactoryCommitIdentityError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CommitIdentity:
    name: str
    email: str

    @classmethod
    def parse(cls, declaration: str) -> "CommitIdentity":
        matched = _DECLARATION.match(declaration.strip())
        if matched is None:
            msg = f'factory_commit_identity must read "Name <email>", not {declaration!r}'
            raise FactoryCommitIdentityError(msg)
        return cls(matched["name"].strip(), matched["email"])

    def env(self) -> dict[str, str]:
        return dict(zip(IDENTITY_ENV_NAMES, (self.name, self.email, self.name, self.email), strict=True))

    def signs(self, name: str, email: str) -> bool:
        return name == self.name and email.casefold() == self.email.casefold()

    def __str__(self) -> str:
        return f"{self.name} <{self.email}>"


@dataclass(frozen=True, slots=True)
class UnreadIdentity(CommitSigner):
    reason: str

    @override
    def signs(self, name: str, email: str) -> bool:
        return False

    def __str__(self) -> str:
        return f"the instance's commit identity ({self.reason})"


def _stored_declaration() -> str | None:
    """The row the instance stores, ``None`` when the database could not be read."""
    ensure_django()
    rows, degraded = load_global_rows()
    return None if degraded else str(rows.get(SETTING_KEY) or "").strip()


def _declared_identity(declared: str) -> CommitIdentity | None:
    return CommitIdentity.parse(declared) if declared else None


def _stored_identity() -> CommitIdentity | None:
    if (declared := _stored_declaration()) is None:
        raise FactoryCommitIdentityError(_UNREAD)
    return _declared_identity(declared)


def factory_commit_identity() -> CommitIdentity | None:
    """The stored declaration; an unread store raises where this read sets Django up, and reads as none elsewhere."""
    if not django_is_ready():
        return _stored_identity()
    return _declared_identity(_stored_declaration() or "")


def own_namespace_signer() -> CommitIdentity | UnreadIdentity | None:
    """Who signs the commits pushed to the instance's own namespace; ``None`` is its bot's login."""
    if commit_account() is CommitAccount.BOT:
        return None
    if (declared := _stored_declaration()) is None:
        return UnreadIdentity(_UNREAD)
    if not declared:
        return UnreadIdentity(f"the {SETTING_KEY} setting is empty")
    try:
        return CommitIdentity.parse(declared)
    except FactoryCommitIdentityError as exc:
        return UnreadIdentity(str(exc))


def identity_env() -> dict[str, str]:
    """The identity variables of the declaration the instance stores."""
    identity = factory_commit_identity()
    return identity.env() if identity is not None else {}


def _adopt(identity: CommitIdentity | None) -> CommitIdentity | None:
    if identity is not None:
        os.environ.update(identity.env())
    return identity


def adopt_factory_identity() -> CommitIdentity | None:
    """Make this process, and every git it starts, author and commit as the identity the instance declares."""
    return _adopt(factory_commit_identity())


@dataclass(frozen=True, slots=True)
class Reauthored:
    count: int = 0
    refusal: str = ""

    @property
    def rewrote_history(self) -> bool:
        return self.count > 0


class _Commit(NamedTuple):
    sha: str
    parents: tuple[str, ...]
    tree: str
    author: tuple[str, str]
    author_date: str
    committer: tuple[str, str]
    committer_date: str
    subject: str


_LOG_FORMAT = "%H%x00%P%x00%T%x00%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd%x00%s%x1e"


def _commits(repo: str, tip: str, held_tips: Sequence[str]) -> list[_Commit]:
    shas = new_commits(Path(repo), tip, held_tips, parents_first=True)
    if shas is None:
        msg = f"the commits {repo} would push could not be read, so their authors cannot be checked"
        raise FactoryCommitIdentityError(msg)
    if not shas:
        return []
    shown = run_checked(
        ["git", "-C", repo, "log", "--no-walk=unsorted", "--date=raw", f"--format={_LOG_FORMAT}", *shas]
    ).stdout
    commits = []
    for record in filter(str.strip, shown.split("\x1e")):
        sha, parents, tree, author, author_email, author_date, committer, committer_email, committer_date, subject = (
            record.strip("\n").split("\x00")
        )
        commits.append(
            _Commit(
                sha,
                tuple(parents.split()),
                tree,
                (author, author_email),
                author_date,
                (committer, committer_email),
                committer_date,
                subject,
            )
        )
    return commits


def _written_by_the_factory(identity: CommitIdentity, commit: _Commit) -> bool:
    return identity.signs(*commit.author)


def _signed_by(identity: CommitIdentity, commit: _Commit) -> bool:
    return _written_by_the_factory(identity, commit) and identity.signs(*commit.committer)


def _message(repo: str, sha: str) -> str:
    return run_checked(["git", "-C", repo, "cat-file", "commit", sha]).stdout.partition("\n\n")[2]


def _person_refusal(identity: CommitIdentity, commits: list[_Commit]) -> str:
    named = "; ".join(f"{c.sha[:10]} by {c.author[0]} <{c.author[1]}> ({c.subject})" for c in commits[:3])
    return (
        f"the push adds {len(commits)} commit(s) a person wrote: {named}. Every new commit is authored and committed "
        f"as {identity}: the ship step re-signs only the commits a factory run made and never "
        "rewrites a person's, so have the factory make the change again, or push it from the person's own branch"
    )


def reauthor_human_commits(
    repo: str | Path, identity: CommitIdentity | None, *, tip: str, held_tips: Sequence[str]
) -> Reauthored:
    """Re-sign the committer of the commits a push adds that *identity* wrote; refuse one a person wrote.

    The commits a push adds are the ones the ref *tip* names reaches that no tip of *held_tips* (the heads the remote
    lists) reaches: what the remote holds, a person's commit or a forge's merge commit included, is never rewritten or
    refused, and the ref rewritten is *tip*, whichever branch is checked out. A new commit the
    factory wrote (its author is the factory identity) whose committer is someone else, a person's git config having
    taken part in a rebase or a merge, is re-signed with the committer set to the factory: trees, messages, authors and
    dates stay. A new commit authored by a person is never rewritten and the call raises, naming it and the identity
    required. No *identity* rewrites nothing.
    """
    if identity is None:
        return Reauthored()
    path = str(repo)
    try:
        commits = _commits(path, tip, held_tips)
        if persons := [commit for commit in commits if not _written_by_the_factory(identity, commit)]:
            raise FactoryCommitIdentityError(_person_refusal(identity, persons))
        if all(_signed_by(identity, commit) for commit in commits):
            return Reauthored()
        return _rewrite(path, identity, commits, tip)
    except CommandFailedError as exc:
        msg = (
            f"the commits {path} would push hold factory commits under a person's committer that could not be "
            f"re-signed: {exc}"
        )
        raise FactoryCommitIdentityError(msg) from exc


def _unchanged(text: str) -> str:
    return text


def _rewrite(
    repo: str,
    identity: CommitIdentity,
    commits: list[_Commit],
    ref: str,
    *,
    edit: Callable[[str], str] = _unchanged,
) -> Reauthored:
    tip = run_checked(["git", "-C", repo, "rev-parse", ref]).stdout.strip()
    mapped: dict[str, str] = {}
    rewritten = 0
    for commit in commits:
        parents = tuple(mapped.get(parent, parent) for parent in commit.parents)
        message = _message(repo, commit.sha)
        edited = edit(message)
        if parents == commit.parents and _signed_by(identity, commit) and edited == message:
            mapped[commit.sha] = commit.sha
            continue
        env = {
            **environ(),
            **identity.env(),
            "GIT_AUTHOR_DATE": commit.author_date,
            "GIT_COMMITTER_DATE": commit.committer_date,
        }
        argv = ["git", "-C", repo, "commit-tree", commit.tree, *(arg for parent in parents for arg in ("-p", parent))]
        mapped[commit.sha] = run_checked(argv, env=env, stdin_text=edited).stdout.strip()
        rewritten += 1
    if (new_tip := mapped.get(tip, tip)) != tip:
        attached = run_allowed_to_fail(["git", "-C", repo, "symbolic-ref", "-q", ref], expected_codes=(0, 1))
        update = ["update-ref", "-m", "rewrite the factory's own commits", attached.stdout.strip() or ref]
        run_checked(["git", "-C", repo, *update, new_tip, tip])
    return Reauthored(rewritten)


def rewrite_own_messages(repo: str | Path, *, ref: str, base: str, edit: Callable[[str], str]) -> Reauthored:
    """Rewrite through *edit* the messages of the commits *ref* reaches beyond *base*: trees, authors and dates stay.

    Nothing is rewritten, and the refusal says why, unless the instance declares its identity and every commit of the
    range is the factory's own: a range holding a person's commit is never rewritten.
    """
    path = str(repo)
    try:
        if (identity := _stored_identity()) is None:
            return Reauthored(
                refusal="no factory commit identity is declared, so whose commits the range holds is unknown"
            )
        commits = _commits(path, ref, [base])
        if persons := [commit for commit in commits if not _written_by_the_factory(identity, commit)]:
            named = ", ".join(f"{c.sha[:10]} by {c.author[1]}" for c in persons[:3])
            return Reauthored(refusal=f"the range holds {len(persons)} commit(s) the factory did not write: {named}")
        return _rewrite(path, identity, commits, ref, edit=edit)
    except (CommandFailedError, FactoryCommitIdentityError) as exc:
        return Reauthored(refusal=f"the messages of {path} could not be rewritten: {exc}")


def _names_a_mailbox(commit: _Commit) -> bool:
    return any(not email.casefold().endswith(f"@{NOREPLY_DOMAIN}") for _, email in (commit.author, commit.committer))


def public_mailbox_refusal(repo: str, tip: str, held_tips: Sequence[str], destination: str) -> str:
    """Why a push to *destination* may not publish its commits' addresses; an unknown destination refuses."""
    if not destination.strip():
        return (
            f"the destination of the push from {repo} is unknown, so the addresses its commits publish cannot be judged"
        )
    if forge_from_remote(destination) != "github" or remote_is_proven_private(destination):
        return ""
    try:
        named = [commit for commit in _commits(repo, tip, held_tips) if _names_a_mailbox(commit)]
    except CommandFailedError as exc:
        return f"the commits {repo} would push to a GitHub repository not proven private could not be read: {exc}"
    if not named:
        return ""
    listed = "; ".join(f"{commit.sha[:10]} ({commit.subject})" for commit in named[:3])
    return (
        f"the push adds {len(named)} commit(s) that would publish an address on a GitHub repository not proven "
        f"private: {listed}. Commits there are authored and committed under a {NOREPLY_DOMAIN} address; declare one "
        f"in {SETTING_KEY}"
    )


def resign_as_factory(repo: str | Path, *, tip: str, held_tips: Sequence[str]) -> Reauthored:
    """Adopt the identity one store read gives, then re-sign a run's commits on *tip*; an unread store refuses."""
    try:
        identity = _adopt(_stored_identity())
        return reauthor_human_commits(repo, identity, tip=tip, held_tips=held_tips)
    except FactoryCommitIdentityError as exc:
        return Reauthored(refusal=str(exc))


def ship_as_factory(repo: str | Path, *, tip: str, held_tips: Sequence[str], destination: str) -> Reauthored:
    """What the ship step runs before it pushes to the URL *destination*: adopt the identity, then re-sign a run's work.

    An identity the database cannot give, a push adding a person's commit, one that cannot be re-signed, or one that
    would publish an address on a public GitHub repository comes back with a ``refusal``: no push.
    """
    resigned = resign_as_factory(repo, tip=tip, held_tips=held_tips)
    if resigned.refusal:
        return resigned
    return Reauthored(resigned.count, public_mailbox_refusal(str(repo), tip, held_tips, destination))


def main(argv: Sequence[str] | None = None) -> int:
    """``export [--refuse-unset]``: shell lines that give the process that evals them the factory's commit identity.

    With nothing stored, ``--refuse-unset`` (the role that hands runs over) stops; any other role warns and starts.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    refuse_unset = arguments == ["export", "--refuse-unset"]
    if arguments != ["export"] and not refuse_unset:
        sys.stderr.write("usage: python -m teatree.core.push.factory_commit_identity export [--refuse-unset]\n")
        return 2
    if (identity := _stored_identity()) is None:
        empty = (
            f"no factory commit identity: the {SETTING_KEY} setting in the database is empty, and the factory's forge "
            "account gave none (the commit-identity step above says why)"
        )
        if not refuse_unset:
            sys.stderr.write(f"entrypoint: WARN {empty}; this role starts and commits as the person git names.\n")
            return 0
        sys.stderr.write(
            f"entrypoint: FATAL {empty}; a run's uncommitted work is committed as it before the run's pod is deleted.\n"
        )
        return 1
    for name, value in identity.env().items():
        sys.stdout.write(f"export {name}={shlex.quote(value)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
