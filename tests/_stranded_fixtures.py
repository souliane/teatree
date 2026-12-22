"""A real checkout one commit ahead of a bare origin, and the worker that publishes what the sweep queues."""

import contextlib
import datetime as dt
import secrets
import string
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agent_sandbox import bot_forge_read
from teatree.core import forge_push
from teatree.core.cleanup.unshipped_work import capture_unshipped_work
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import E2eMandatoryRun, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.task_handoff import record_deferred_question
from teatree.core.push import new_commit_gate
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.hooks import push_proof
from teatree.loop.queue_drain import drain_ready_batch
from teatree.seam_default import overlay_settings
from teatree.utils import singleton
from teatree.utils.git_run import git_env_without_overrides
from tests._forge_rules_git_kit import Forge as RuledForge
from tests._forge_rules_git_kit import forge_api_base
from tests.teatree_started_tickets.test_started_tickets import _OVERLAY, _started

BRANCH = "factory/680-stranded"
PUSH_JOB_SUFFIX = ".push_stranded_branches"
_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false")
_E2E_NOTE = "https://gitlab.com/example-group/example-product/-/merge_requests/58#note_5001"
_TOKEN_ALPHABET = string.ascii_letters + string.digits


def scanner_finding() -> str:
    """A value gitleaks' github-pat rule reports, built at run time so that no source line holds one."""
    return "ghp_" + "".join(secrets.choice(_TOKEN_ALPHABET) for _ in range(36))


def git(*args: str, cwd: Path) -> str:
    done = subprocess.run(
        ["git", *_IDENTITY, *args], cwd=cwd, check=True, capture_output=True, text=True, env=git_env_without_overrides()
    )
    return done.stdout.strip()


@dataclass(frozen=True, slots=True)
class Slot:
    """A checkout one commit ahead of the origin it was cloned from."""

    path: Path
    origin: Path

    @classmethod
    def build(cls, root: Path, *, repo: str = "example-product") -> "Slot":
        origin, path = root / f"{repo}-origin.git", root / "slot" / repo
        git("init", "-q", "--bare", "-b", "main", str(origin), cwd=root)
        git("clone", "-q", str(origin), str(path), cwd=root)
        for key, value in (("user.name", "t"), ("user.email", "t@example.test"), ("commit.gpgsign", "false")):
            git("config", key, value, cwd=path)  # the worker's merge of a moved remote commits as its configured user
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=path)
        git("push", "-q", "origin", "HEAD:main", cwd=path)
        git("checkout", "-q", "-b", BRANCH, cwd=path)
        git("push", "-q", "-u", "origin", BRANCH, cwd=path)
        slot = cls(path, origin)
        slot.commit("work.txt")
        return slot

    def commit(self, name: str) -> None:
        (self.path / name).write_text(f"{name}\n")
        git("add", name, cwd=self.path)
        git("commit", "-q", "-m", f"finished {name}", cwd=self.path)

    @property
    def local_head(self) -> str:
        return git("rev-parse", BRANCH, cwd=self.path)

    @property
    def origin_head(self) -> str:
        return git("rev-parse", "--verify", "--quiet", BRANCH, cwd=self.origin) if self.has_origin_branch else ""

    @property
    def has_origin_branch(self) -> bool:
        return bool(git("branch", "--list", BRANCH, cwd=self.origin))

    def diverge_origin(self, root: Path, *, name: str = "elsewhere.txt") -> None:
        """Another clone pushes a commit to the branch; naming ``work.txt`` makes it conflict with the slot's own."""
        other = root / "other"
        git("clone", "-q", "-b", BRANCH, str(self.origin), str(other), cwd=root)
        (other / name).write_text("someone else\n")
        git("add", name, cwd=other)
        git("commit", "-q", "-m", "someone else", cwd=other)
        git("push", "-q", "origin", BRANCH, cwd=other)

    def delete_origin_branch_from_a_second_clone(self, root: Path) -> None:
        git("clone", "-q", str(self.origin), str(root / "deleter"), cwd=root)
        git("push", "-q", "origin", "--delete", BRANCH, cwd=root / "deleter")


@dataclass
class OpenMergeRequest:
    """The forge's answer about a ticket's open merge request: the head it names, or none when ``head`` is empty."""

    head: str = ""
    reads: int = 0

    def live_head_read(self) -> LiveHeadRead:
        self.reads += 1
        return LiveHeadRead.of(self.head) if self.head else LiveHeadRead(sha="", unreadable=True)

    def live_head_sha(self) -> str:
        return self.head

    def pr_merge_state(self) -> SimpleNamespace:
        return SimpleNamespace(state="OPENED" if self.head else "UNKNOWN")

    @property
    def backend(self) -> "OpenMergeRequest":
        return self

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> dict[str, object]:
        return {"source_branch": BRANCH}

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        return [{"old_path": "docs/notes.md", "new_path": "docs/notes.md", "diff": "+notes\n"}]

    @contextlib.contextmanager
    def served(self) -> Iterator["OpenMergeRequest"]:
        with patch.object(CodeHostQuery, "for_ref", side_effect=lambda _ref, **_kwargs: self):
            yield self


@contextlib.contextmanager
def served_per_repo(answers: dict[str, OpenMergeRequest]) -> Iterator[None]:
    with patch.object(CodeHostQuery, "for_ref", side_effect=lambda ref, **_kwargs: answers[ref.slug]):
        yield


OWNER = "the-owner"


@dataclass
class Forge:
    """The code host's answers: the open merge request on a branch, ``None`` when unknown, and who wrote it."""

    open_request: str | Exception | None = ""
    author: str = ""
    asked: list[str] = field(default_factory=list)

    def fetch_open_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        self.asked.append(branch)
        if isinstance(self.open_request, Exception):
            raise self.open_request
        return self.open_request

    def get_pr_author(self, *, pr_url: str) -> str:
        return self.author

    @staticmethod
    def current_user() -> str:
        return OWNER


@contextlib.contextmanager
def forge_answering(open_request: str | Exception | None = "", *, author: str = "") -> Iterator[Forge]:
    forge = Forge(open_request, author)
    with patch("teatree.core.backend_factory.code_host_for_repo_from_overlay", return_value=forge):
        yield forge


def record_open_merge_request(ticket: Ticket, *, repo: str = "example-product", iid: int = 58) -> PullRequest:
    slug = f"example-group/{repo}"
    if (recorded := PullRequest.objects.filter(ticket=ticket, repo=slug).first()) is not None:
        return recorded
    return PullRequest.objects.create(
        ticket=ticket,
        overlay=_OVERLAY,
        url=f"https://gitlab.com/{slug}/-/merge_requests/{iid}",
        repo=slug,
        iid=str(iid),
    )


def record_checkout(ticket: Ticket, slot: Slot, *, repo: str = "example-product") -> None:
    Worktree.objects.create(
        ticket=ticket, overlay=_OVERLAY, repo_path=repo, branch=BRANCH, extra={"worktree_path": str(slot.path)}
    )


def held(slot: Slot, number: int, state: str) -> Ticket:
    """A ticket whose checkout holds local commits that no remote has."""
    ticket = _started(number, state=state)
    record_checkout(ticket, slot)
    return ticket


def stranded(slot: Slot, number: int, state: str, *, captured: bool = False) -> Ticket:
    """A ticket whose local commits the drain owes a push."""
    ticket = held(slot, number, state)
    if captured:
        assert capture_unshipped_work(
            slot.path, branch=BRANCH, overlay=_OVERLAY, artifact_root=slot.path.parent / "bundles"
        )
    return ticket


_OWNER_STOP = {
    "needs_user_input": True,
    "user_input_reason": "Which branch should the work land on?",
    "user_input_kind": "architecture",
    "user_input_checked": ["The ticket names two possible target branches."],
    "user_input_card": {
        "why": "Only you can choose the target branch.",
        "blocker": "The work cannot continue until a branch is chosen.",
        "options": [
            {"label": "Default", "description": "I land it on the default branch.", "recommended": True},
            {"label": "Release", "description": "I land it on the release branch."},
        ],
    },
}


def stopped_for_input(ticket: Ticket, *, card_dismissed: bool = True) -> DeferredQuestion:
    """A coding attempt that ended on ``needs_user_input``, its owner card recorded by core's park path."""
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="coding"),
        phase="coding",
        status=Task.Status.COMPLETED,
    )
    attempt = TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, result=_OWNER_STOP)
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - dt.timedelta(hours=48))
    card = record_deferred_question(task)
    assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
    if card_dismissed:
        DeferredQuestion.objects.filter(pk=card.pk).update(dismissed_at=timezone.now())
    return card


def e2e_task(ticket: Ticket, *, ended: bool = False) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="e2e")
    if ended:
        return Task.objects.create(ticket=ticket, session=session, phase="e2e", status=Task.Status.COMPLETED)
    task = Task.objects.create(ticket=ticket, session=session, phase="e2e")
    task.claim(claimed_by="loop-slot")
    return task


def record_green_e2e_run(ticket: Ticket, head: str, *, note: str = _E2E_NOTE) -> None:
    E2eMandatoryRun.record_evidence(
        ticket=ticket,
        head_sha=head,
        spec="e2e/specs/specs/page.spec.ts",
        evidence=E2eRunEvidence(result="green", posted_url=note, target="dev"),
    )


def push_jobs(job_suffix: str = PUSH_JOB_SUFFIX) -> list[DBTaskResult]:
    return list(DBTaskResult.objects.filter(task_path__endswith=job_suffix).order_by("enqueued_at"))


def pushes_of(job: DBTaskResult) -> list[dict[str, str | bool]]:
    """What the worker recorded for each checkout it was asked to push."""
    return (job.return_value or {}).get("pushes", [])


def run_worker() -> int:
    """What the worker does with the queue: claim and run every READY job, which here may only be a push."""
    foreign = DBTaskResult.objects.ready().exclude(task_path__endswith=PUSH_JOB_SUFFIX)
    assert not foreign.exists(), f"the queue holds a job a test must not run: {[row.task_path for row in foreign]}"
    return drain_ready_batch(max_jobs=10)


def stand_no_worker_up(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-process drain stands down for a live worker; this host's flock must not decide a test."""
    monkeypatch.setattr(singleton, "DATA_DIR", root / "singletons")
    (root / "singletons").mkdir()


_ROUTED = ForgeTokenResolution(
    "gitlab_token", "owner", ForgeTokenState.TOKEN, token="gitlab-routed-" + "value", pass_key="owner/" + "gitlab"
)


def route_worker_pushes(forge: RuledForge, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``push_branch`` reaches *forge* as the worker does: its account home, a routed token, no forge identity read."""
    monkeypatch.setattr(push_proof, "account_home", lambda: forge.home)
    for name, value in forge.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(overlay_settings, "GITLAB_URL", f"{forge_api_base()}/{forge.table}/api/v4")
    monkeypatch.setattr(bot_forge_read, "factory_bot_token", lambda: "a-bot-token")
    monkeypatch.setattr(forge_push, "resolve_repo_token", lambda *_args, **_kwargs: _ROUTED)
    monkeypatch.setattr(new_commit_gate, "bot_push_error", lambda **_kwargs: "")
    stand_no_worker_up(root, monkeypatch)
