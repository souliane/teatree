"""One ticket's life on real models, a bare git remote and a fake clock, with the five invariants rework must never break.

``Life.step()`` wraps one thing that happens to the ticket; after it, every invariant is read and a breach fails the step.
"""

import asyncio
import importlib.util
import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Self
from unittest.mock import MagicMock, patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.apps import apps
from django.db import models
from django.db.models import Max
from django.db.models.functions import Cast
from django.db.models.signals import post_save
from django.utils import timezone

from teatree.agent_sandbox import bridge, dispatch
from teatree.agents.compaction_guard import GuardedHarness
from teatree.agents.runner_heartbeat import drive_with_heartbeat
from teatree.agents.runner_refusal_feedback import refusal_follow_up
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.factory.task_relevance import irrelevance_reason, stored_phase_key
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import CredentialSource
from teatree.core.merge.head_carry_over import PatchLineage
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, FailureKind
from teatree.core.models import ReviewVerdict, Session, Task, TaskAttempt, Ticket
from teatree.loop.scanners.head_lineage import head_is_carried
from teatree.started_tickets import push_job
from tests._control_plane import measured_places
from tests._routed_dispatch_kit import SdkMessage
from tests._stranded_fixtures import Slot, git, record_checkout
from tests.teatree_agent_sandbox.test_agent_sandbox_dispatch import _sandbox_environment
from tests.teatree_agents.test_in_session_refusal_feedback import _FollowUpSession, _Harness, _runtime
from tests.teatree_started_tickets.test_started_tickets import _started

type InputKey = tuple[int, str, str]


def _fake_clock_class() -> type:
    path = Path(__file__).parents[1] / "tests" / "teatree_loop" / "_board_reconcile_clock.py"
    spec = importlib.util.spec_from_file_location("board_reconcile_clock", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FakeClock


FakeClock = _fake_clock_class()

UNCHANGED_PATCH = PatchLineage(old_patch_id="p" * 40, new_patch_id="p" * 40, descends=True, added_all_merges=True)


class SetupError(Exception):
    """A scenario's own setup is wrong; unlike a breached invariant, an expected failure never absorbs it."""


def given(message: str, *, holds: bool) -> None:
    if not holds:
        raise SetupError(message)


def tree_of(checkout: Path) -> str:
    """The tree of everything in the checkout, tracked changes and untracked files included, hooks never run."""
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        for args in (["read-tree", "HEAD"], ["add", "-A"]):
            subprocess.run(["git", "-C", str(checkout), *args], env=env, check=True, capture_output=True)
        done = subprocess.run(
            ["git", "-C", str(checkout), "write-tree"], env=env, check=True, capture_output=True, text=True
        )
    return done.stdout.strip()


def remote_trees(origin: Path) -> set[str]:
    refs = git("for-each-ref", "--format=%(refname)", cwd=origin).split()
    return {git("rev-parse", f"{ref}^{{tree}}", cwd=origin) for ref in refs}


def sending_what_it_is_handed(*, repo: str, branch: str | BranchRef, **_given: object) -> PushOutcome:
    """The sanctioned push to the real bare remote: it sends the pinned commit, or the live tip of a bare name."""
    ref = branch if isinstance(branch, BranchRef) else BranchRef(branch)
    git("push", "-q", "origin", f"{ref.source}:{ref.qualified}", cwd=Path(repo))
    return PushOutcome(
        ok=True,
        branch=ref.name,
        remote="origin",
        credential_source=CredentialSource.OVERLAY_ROUTE,
        pushed_sha=git("rev-parse", ref.source, cwd=Path(repo)),
    )


def really_pushing(slot: Slot) -> AbstractContextManager[MagicMock]:
    """The sanctioned push, answered by the real bare remote: committed work reaches it and nothing else does."""
    return patch.object(push_job, "push_branch", side_effect=sending_what_it_is_handed)


@contextmanager
def a_full_pool(monkeypatch: pytest.MonkeyPatch, root: Path) -> Iterator[None]:
    """A sandbox the run demands, whose only seat is held."""
    for name, value in _sandbox_environment(root, root / "slots").items():
        monkeypatch.setenv(name, value)
    measured_places(monkeypatch, 1)
    assert dispatch.SlotSeats.promise("push:0", lease_seconds=600)
    yield
    bridge.stop_serving()


def drive_turns(task: Task, *turns: list[SdkMessage], phase: str) -> tuple[HarnessOutcome, _FollowUpSession]:
    session = _FollowUpSession(turns)
    check = partial(refusal_follow_up, task, phase=phase, harness="claude_sdk", route_candidate_index=None)
    harness = GuardedHarness(harness=_Harness(session), guard=session.guard, name="claude_sdk", refusal_check=check)
    return asyncio.run(drive_with_heartbeat(task, "brief", ClaudeAgentOptions(), harness, runtime=_runtime())), session


def cancelled_ticket(number: int, *, reason: str) -> Ticket:
    ticket = _started(number, state=Ticket.State.PLAN_RECORDED)
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="coding"),
        phase="coding",
        status=Task.Status.FAILED,
        failure_reason=f"{CANCELLED_PREFIX}{reason}",
        failure_kind=FailureKind.CANCELLED,
    )
    TaskAttempt.objects.create(
        task=task, ended_at=timezone.now(), exit_code=1, error=task.failure_reason, result={"cancel_source": "owner"}
    )
    return ticket


def rows_naming(text: str) -> list[str]:
    """Every row, in any store, whose text, name or JSON carries *text*: where a reason was written down."""
    found: list[str] = []
    for model in apps.get_models():
        for column in model._meta.concrete_fields:
            if isinstance(column, models.CharField | models.TextField | models.JSONField):
                holds = model.objects.annotate(held=Cast(column.name, models.TextField())).filter(held__icontains=text)
                found.extend(f"{model.__name__}.{column.name}" for _ in holds[:1])
    return found


def claimed_coding_task(life: "Life", ticket: Ticket) -> Task:
    record_checkout(ticket, life.slot)
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
    )
    task.claim(claimed_by="loop-slot")
    return task


def unchanged_patch(**_: object) -> PatchLineage:
    return UNCHANGED_PATCH


@dataclass
class Life:
    clock: FakeClock = field(default_factory=FakeClock)
    slot: Slot | None = None
    ended_trees: list[str] = field(default_factory=list)
    moved_heads: list[tuple[str, int, str, str]] = field(default_factory=list)
    unseated: set[int] = field(default_factory=set)
    keys: dict[int, InputKey] = field(default_factory=dict)
    breaches: list[str] = field(default_factory=list)

    def __enter__(self) -> Self:
        post_save.connect(self._on_task_saved, sender=Task, dispatch_uid=f"life-{id(self)}")
        return self

    def __exit__(self, *_: object) -> None:
        post_save.disconnect(sender=Task, dispatch_uid=f"life-{id(self)}")

    def end_attempt(self) -> None:
        assert self.slot is not None
        self.ended_trees.append(tree_of(self.slot.path))

    def finish(self, task: Task, **result: object) -> TaskAttempt:
        """The task ends with a durable result, without the phase machine's side effects."""
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        return TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=0, result={"summary": "done", **result}
        )

    def move_head(self, *, slug: str, pr_id: int, old: str, new: str, host_kind: str) -> bool:
        """The head moved with the patch unchanged; the sweep then asks whether the records follow."""
        self.moved_heads.append((slug, pr_id, old, new))
        return head_is_carried(slug=slug, pr_id=pr_id, head_sha=new, host_kind=host_kind, reader=unchanged_patch)

    @contextmanager
    def step(self) -> Iterator[None]:
        self._key_unkeyed(self._fingerprint())
        fingerprint, last = self._fingerprint(), Task.objects.aggregate(top=Max("pk"))["top"] or 0
        yield
        for task in Task.objects.filter(pk__gt=last).order_by("pk"):
            self._read_input_key(task, fingerprint)
        self._read_the_rest(last)
        breaches, self.breaches = self.breaches, []
        assert not breaches, "; ".join(breaches)

    def _fingerprint(self) -> str:
        if self.slot is None or not self.slot.has_origin_branch:
            return ""
        return self.slot.origin_head

    def _key_unkeyed(self, fingerprint: str) -> None:
        for task in Task.objects.exclude(pk__in=self.keys):
            self.keys[task.pk] = (task.ticket_id, stored_phase_key(task.phase), fingerprint)

    def _durable(self, task_pk: int) -> bool:
        return TaskAttempt.objects.filter(task_id=task_pk, error="").exclude(result={}).exists()

    def _read_input_key(self, task: Task, fingerprint: str) -> None:
        key = (task.ticket_id, stored_phase_key(task.phase), fingerprint)
        twins = [pk for pk, other in self.keys.items() if other == key and self._durable(pk)]
        if twins:
            self.breaches.append(
                f"invariant 1: task {task.pk} repeats the input of task {twins[0]}, which left a result"
            )
        self.keys[task.pk] = key

    def _read_the_rest(self, last: int) -> None:
        for task in Task.objects.filter(pk__gt=last, status__in=Task.Status.active()):
            if (reason := irrelevance_reason(task)) is not None:
                self.breaches.append(f"invariant 3: task {task.pk} was created already retired: {reason}")
        for slug, pr_id, old, new in self.moved_heads:
            verdicts = ReviewVerdict.objects
            if verdicts.verdicts_at(slug=slug, pr_id=pr_id, head_sha=old) and not verdicts.verdicts_at(
                slug=slug, pr_id=pr_id, head_sha=new
            ):
                self.breaches.append(f"invariant 4: {slug}#{pr_id} has a verdict at {old[:8]} and none at {new[:8]}")
        if seatless := TaskAttempt.objects.filter(task_id__in=self.unseated):
            self.breaches.append(f"invariant 5: task {seatless[0].task_id} never had a seat and has an attempt row")

    def _on_task_saved(self, *, created: bool, **_: object) -> None:
        if created and self.slot is not None and (missing := set(self.ended_trees) - remote_trees(self.slot.origin)):
            self.breaches.append(
                f"invariant 2: a task was minted while {len(missing)} finished tree(s) were not on the remote"
            )
