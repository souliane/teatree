"""Fixtures for the held-ticket tests: real git checkouts, the forge over httpx, and a reviewed author ticket."""

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.forge_client import gitlab_client
from teatree.utils import git_run
from tests._ssh_forge import ssh_forge_config

OVERLAY = "t3-teatree"
SLUG = "example-group/tooling/example-factory"
ISSUE = f"https://gitlab.com/{SLUG}/-/work_items/{{}}"
_WRITE_SQL = re.compile(r"^(SAVEPOINT|RELEASE|ROLLBACK|BEGIN|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_REPO_SELECTORS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def own_repo_env() -> dict[str, str]:
    """The environment without the variables a git hook sets, which would aim every fixture command at the hook's repo."""
    return {key: value for key, value in os.environ.items() if key not in _REPO_SELECTORS}


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=own_repo_env()
    )
    return done.stdout.strip()


class Checkouts:
    """Clones whose origin lives on the forge, and the linked worktrees cut from them under one workspaces root."""

    def __init__(self, base: Path, *, slug: str = SLUG) -> None:
        self.base = base
        self.slug = slug
        self.root = base / "workspaces"
        self.root.mkdir()
        self._clones: dict[str, Path] = {}

    def clone(self, repo: str) -> Path:
        if repo not in self._clones:
            forge = self.base / "forge" / repo
            origin = forge / f"{self.slug}.git"
            origin.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=own_repo_env())
            clone = self.base / "clones" / repo
            subprocess.run(
                ["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True, env=own_repo_env()
            )
            git(clone, "config", "user.email", "fixture@example.test")
            git(clone, "config", "user.name", "fixture")
            git(clone, "commit", "-q", "--allow-empty", "-m", "base")
            git(clone, "push", "-q", "origin", "main")
            git(clone, "remote", "set-head", "origin", "main")
            git(clone, "remote", "set-url", "origin", f"git@gitlab.com:{self.slug}.git")
            for key, value in ssh_forge_config(forge).items():
                git(clone, "config", key, value)
            self._clones[repo] = clone
        return self._clones[repo]

    def cut(self, ticket_dir: str, branch: str, *, ahead: bool, repo: str = "example-factory") -> Path:
        path = self.root / ticket_dir / repo
        git(self.clone(repo), "worktree", "add", "-q", "-b", branch, "--no-track", str(path), "origin/main")
        if ahead:
            git(path, "commit", "-q", "--allow-empty", "-m", "work")
        return path


def write_statements(queries: CaptureQueriesContext) -> list[str]:
    """The transaction and write SQL a block ran: each one is the control DB's write lock taken."""
    return [query["sql"] for query in queries if _WRITE_SQL.match(query["sql"])]


def checkout_state(checkout: Path) -> tuple[object, ...]:
    """Everything a read could change in a linked worktree: its files, its git dir, and the refs and config of its clone."""
    admin = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
    return (
        {str(p.relative_to(checkout)): p.read_bytes() for p in sorted(checkout.rglob("*")) if p.is_file()},
        {str(p.relative_to(admin)): p.read_bytes() for p in sorted(admin.rglob("*")) if p.is_file()},
        git(checkout, "for-each-ref", "--format=%(refname) %(objectname)"),
        git(checkout, "config", "--local", "--list"),
        git(checkout, "worktree", "list", "--porcelain"),
    )


@contextmanager
def git_subcommands(*, on_first: Callable[[], object] | None = None) -> Iterator[set[str]]:
    """Yield the set of git subcommands run through core's runners, so a test can pin them to reads.

    *on_first* runs before the first of them, so a test can land a concurrent write while a ticket is being read.
    """
    seen: set[str] = set()
    before = [on_first] if on_first else []

    def recording(real: Callable[..., object]) -> Callable[..., object]:
        def run(argv: list[str], *args: object, **kwargs: object) -> object:
            seen.add(argv[3])
            while before:
                before.pop()()
            return real(argv, *args, **kwargs)

        return run

    with (
        patch.object(git_run, "run_allowed_to_fail", recording(git_run.run_allowed_to_fail)),
        patch.object(git_run, "run_checked", recording(git_run.run_checked)),
    ):
        yield seen


def _tip(branch: str, extended: tuple[str, ...]) -> str:
    return f"{branch}-tip-after-the-merge" if branch in extended else f"{branch}-tip"


@contextmanager
def forge(
    *,
    branches: tuple[tuple[str, bool], ...] = (),
    merged: tuple[str, ...] = (),
    extended: tuple[str, ...] = (),
    answer: httpx.Response | None = None,
    on_ask: Callable[[], object] | None = None,
) -> Iterator[list[str]]:
    """Answer the forge's branch and merged-MR reads over httpx, with *answer* verbatim when given; yield what was asked.

    A merged MR carries the tip its branch had when it merged, so a branch named in *extended* has moved past it.
    *on_ask* runs on every read, before the answer: it lands a concurrent write while a ticket is being read, or
    raises what the transport would not turn into an ``httpx`` error.
    """
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if on_ask is not None:
            on_ask()
        if answer is not None:
            return answer
        if request.url.path.endswith("/repository/branches"):
            prefix = request.url.params["search"].removeprefix("^")
            return httpx.Response(
                200,
                json=[
                    {"name": name, "merged": is_merged, "commit": {"id": _tip(name, extended)}}
                    for name, is_merged in branches
                    if name.startswith(prefix)
                ],
            )
        source = request.url.params["source_branch"]
        return httpx.Response(
            200, json=[{"iid": 1, "source_branch": source, "sha": _tip(source, ())}] if source in merged else []
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with (
        patch.object(gitlab_client.pooled_http, "request", side_effect=client.request),
        patch.object(gitlab_client, "_gitlab_token", return_value="glpat-test"),
    ):
        yield asked


def reviewed(number: int, *, state: str = Ticket.State.TESTED, url: str | None = None) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay=OVERLAY,
        issue_url=ISSUE.format(number) if url is None else url,
    )
    ticket.record_review_context(
        ticket.issue_url or "https://example.test/work-item/1",
        ["https://example.test/specification/1"],
        "Checked the fixture's requirements and referenced document against the diff",
    )
    return ticket


def complete_review(ticket: Ticket, *, head: str = "a" * 40) -> None:
    session = Session.objects.create(ticket=ticket, agent_id="reviewing")
    task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.PENDING)
    task.claim(claimed_by="loop")
    verdict = {"verdict": "merge_safe", "reviewed_sha": head}
    TaskAttempt.objects.create(task=task, exit_code=0, result={"review_verdict": verdict})
    task.complete()


def row(ticket: Ticket, path: Path | str = "/gone", branch: str = "x-branch") -> Worktree:
    return Worktree.objects.create(
        ticket=ticket, overlay=OVERLAY, repo_path="example-factory", branch=branch, extra={"worktree_path": str(path)}
    )


class SettleCase(TestCase):
    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkouts = Checkouts(base)
        self.enterContext(patch("teatree.started_tickets.workspace.worktree_root", return_value=self.checkouts.root))
        self.enterContext(
            patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=self.checkouts.root)
        )
        self.notify = self.enterContext(patch("teatree.core.review.shipping_hold_notice.notify_user"))

    def held(
        self, number: int, *, row_at: Path | str | None = None, branch: str = "x-branch", url: str | None = None
    ) -> Ticket:
        ticket = reviewed(number, url=url)
        if row_at is not None:
            row(ticket, row_at, branch)
        with self.captureOnCommitCallbacks(execute=True):
            head = git(Path(row_at), "rev-parse", "HEAD") if row_at and Path(row_at).is_dir() else "a" * 40
            complete_review(ticket, head=head)
        return Ticket.objects.get(pk=ticket.pk)

    def live(self, number: int, *, state: str = Ticket.State.CODED, url: str | None = None) -> Ticket:
        ticket = reviewed(number, state=state, url=url)
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.PENDING)
        return ticket
