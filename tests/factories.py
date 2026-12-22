"""Factory Boy factories for teatree core models used in DB-backed tests.

These build rows directly via the ORM (``DjangoModelFactory`` ⇒
``objects.create``), deliberately bypassing guarded model factories like
``MergeClear.issue()`` so a test can construct an *invalid* row and prove the
merge-time gate refuses it independently of the issue-time gate.
"""

from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import factory
from factory.django import DjangoModelFactory

from teatree.core.backend_protocols import DraftState
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import (
    EvalRunRecord,
    EvalScenarioResult,
    EvalVerdict,
    ImplementedIssueMarker,
    IncomingEvent,
    MergeAudit,
    MergeClear,
    MergeVoid,
    OwnerGrant,
    OwnerGrantUse,
    PullRequest,
    RedCardSignal,
    RedMrFixAttempt,
    ReplyDispatch,
    ReviewVerdict,
    Rubric,
    RubricCriterion,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    TicketTransition,
    Worktree,
)
from teatree.core.models.pending_pull_request import SerializedPrSpec
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.core.pr_message import PrMessage
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Iterable
    from contextlib import AbstractContextManager

_FORTY_HEX = "c" * 40

#: The adequate manifest a fixture plan carries — substantive where the fixture really
#: does declare something, an explicit reasoned negative where it does not. Deliberately
#: NOT bypass-shaped (``test_strategy`` carries content), so a fixture plan never reads as
#: the human-authorized plan-bypass and never waives the rubric.
TEST_ADEQUACY: PlanAdequacy = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(none_reason="a fixture ticket touches no seam"),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares no acceptance criteria"),
)


def record_test_plan(ticket: Ticket, *, plan_text: str = "test plan", recorded_by: str = "tests") -> PlanArtifact:
    """An adequate, base-bound plan on *ticket* — the guarded factory every fixture goes through."""
    return PlanArtifact.record(
        ticket=ticket,
        plan_text=plan_text,
        recorded_by=recorded_by,
        base_sha=_FORTY_HEX,
        adequacy=TEST_ADEQUACY,
    )


#: The head the ``readable_ship_tree`` fixture answers for every checkout git cannot read.
SHIP_HEAD = "f" * 40


def merge_safe_review_verdict(reviewed_sha: str = "") -> dict[str, str]:
    """The ``review_verdict`` a reviewing task returns when it judged *reviewed_sha* merge_safe."""
    return {"verdict": "merge_safe", **({"reviewed_sha": reviewed_sha} if reviewed_sha else {})}


def record_merge_safe_self_review(ticket: Ticket, head: str = SHIP_HEAD) -> Task:
    """A completed reviewing task that judged *head* merge_safe: what ship asks of the exact head."""
    session = ticket.sessions.first() or Session.objects.create(overlay=ticket.overlay, ticket=ticket)
    task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
    task.claim(claimed_by="test-worker")
    task.complete_with_attempt(result={"review_verdict": merge_safe_review_verdict(head)})
    return task


def waive_rubric(ticket: Ticket) -> PlanArtifact:
    """Record the human-authorized plan bypass on *ticket*."""
    return PlanArtifact.record_bypass(
        ticket=ticket,
        plan_text="[audited bypass by tests] fixture",
        recorded_by="tests",
    )


def planned_ticket(**kwargs: object) -> Ticket:
    """A ticket carrying the recorded plan every real implementing dispatch has.

    The plan-before-dispatch gate (``core.models.plan_decision``) refuses a
    coder / tester / e2e / debugger on a ticket where nobody recorded a decision
    about scope, so a bare ``Ticket.objects.create()`` is a state no production
    implementing dispatch is ever in. Tests whose subject is something ELSE — a
    usage limit, an envelope refusal, a harness pin — build their ticket here so
    they exercise the path they mean to.
    """
    ticket = Ticket.objects.create(**kwargs)
    record_test_plan(ticket)
    return ticket


class TicketFactory(DjangoModelFactory[Ticket]):
    class Meta:
        model = Ticket

    overlay = "t3-teatree"

    class Params:
        shipped = factory.Trait(state=Ticket.State.REVIEW_REQUESTED)


def ticket_at(issue_url: str) -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=issue_url)


def loop_schedule_row(scheme: LoopAnchorScheme) -> Ticket:
    return ticket_at(scheme.url("t3-teatree"))


class MergeClearFactory(DjangoModelFactory[MergeClear]):
    class Meta:
        model = MergeClear

    ticket = factory.SubFactory(TicketFactory, shipped=True)
    pr_id = factory.Sequence(lambda n: 900 + n)
    slug = "souliane/teatree"
    reviewed_sha = _FORTY_HEX
    reviewer_identity = "cold-reviewer"
    gh_verify_result = MergeClear.VerifyResult.GREEN
    blast_class = MergeClear.BlastClass.LOGIC
    host_kind = "gitlab"

    class Params:
        pending = factory.Trait(gh_verify_result=MergeClear.VerifyResult.PENDING)
        failed = factory.Trait(gh_verify_result=MergeClear.VerifyResult.FAILED)
        substrate = factory.Trait(blast_class=MergeClear.BlastClass.SUBSTRATE)
        docs = factory.Trait(blast_class=MergeClear.BlastClass.DOCS)


class MergeAuditFactory(DjangoModelFactory[MergeAudit]):
    class Meta:
        model = MergeAudit

    clear = factory.SubFactory(MergeClearFactory)
    merged_sha = _FORTY_HEX
    required_checks_status = "green"


class MergeVoidFactory(DjangoModelFactory[MergeVoid]):
    class Meta:
        model = MergeVoid

    host_kind = "gitlab"
    slug = "example-org/example-repo"
    pr_id = 41
    pr_url = factory.LazyAttribute(lambda void: f"https://gitlab.com/{void.slug}/-/merge_requests/{void.pr_id}")
    merged_sha = _FORTY_HEX
    content_head = "d" * 40
    merge_base = "e" * 40
    default_branch = "main"
    default_tip = "f" * 40
    changed_paths = factory.LazyFunction(lambda: ["src/a.py", "src/b.py"])
    evidence = factory.LazyFunction(lambda: {"tickets": [], "kept": [], "pull_requests": [], "open_clears": []})
    reason = "history rewrite dropped the change"
    actor = "alice"


def merge_void(*, tickets: "Iterable[Ticket]" = (), **overrides: object) -> MergeVoid:
    void = cast("MergeVoid", MergeVoidFactory(**overrides))
    void.tickets.add(*tickets)
    return void


class RedMrFixAttemptFactory(DjangoModelFactory[RedMrFixAttempt]):
    class Meta:
        model = RedMrFixAttempt

    pr_url = factory.Sequence(lambda n: f"https://gitlab.com/souliane/teatree/-/merge_requests/{900 + n}")
    head_sha = factory.Sequence(lambda n: f"{n:040x}")
    overlay = "t3-teatree"


class TicketTransitionFactory(DjangoModelFactory[TicketTransition]):
    """Backdate ``created_at`` (``auto_now_add``) with ``update()`` after build."""

    class Meta:
        model = TicketTransition

    ticket = factory.SubFactory(TicketFactory)
    from_state = Ticket.State.WORK_STARTED
    to_state = Ticket.State.CODED


class RedCardSignalFactory(DjangoModelFactory[RedCardSignal]):
    class Meta:
        model = RedCardSignal

    overlay = "t3-teatree"
    channel = "C123"
    slack_ts = factory.Sequence(lambda n: f"1700000000.{n:06d}")
    signal_kind = RedCardSignal.Kind.RED_CARD_TEXT
    user_id = "U123"


class ReviewVerdictFactory(DjangoModelFactory[ReviewVerdict]):
    class Meta:
        model = ReviewVerdict

    ticket = factory.SubFactory(TicketFactory, shipped=True)
    pr_id = factory.Sequence(lambda n: 900 + n)
    slug = "souliane/teatree"
    reviewed_sha = _FORTY_HEX
    verdict = ReviewVerdict.Verdict.MERGE_SAFE
    reviewer_identity = "cold-reviewer"
    blast_class = MergeClear.BlastClass.LOGIC
    gh_verify_result = MergeClear.VerifyResult.GREEN
    findings = factory.LazyFunction(list)

    class Params:
        hold = factory.Trait(
            verdict=ReviewVerdict.Verdict.HOLD,
            gh_verify_result=MergeClear.VerifyResult.FAILED,
        )


def clean_review_at(mr_url: str, head_sha: str) -> ReviewVerdict:
    """The factory's own ``merge_safe`` review bound to *head_sha* of *mr_url*: what its review request waits for."""
    ref = pr_ref_from_url(mr_url)
    assert ref is not None, mr_url
    return ReviewVerdict.record(
        pr_id=ref.pr_id, slug=ref.slug, reviewed_sha=head_sha, verdict="merge_safe", reviewer_identity="cold-reviewer"
    )


@dataclass(frozen=True, slots=True)
class OneHeadForge:
    """Our open, non-draft, green merge requests *listed* at *head*, with no notes and a title their check passes."""

    head: str
    listed: tuple[str, ...] = ()
    title: str = "fix(scope): the thing"

    def current_user(self) -> str:
        return "the-owner"

    def fetch_live_head_sha(self, **_where: object) -> str:
        return self.head

    def list_pr_comments(self, **_where: object) -> list[dict[str, object]]:
        return []

    def list_my_prs(self, **_where: object) -> list[dict[str, object]]:
        return [
            {
                "web_url": url,
                "title": self.title,
                "sha": self.head,
                "head_pipeline": {"sha": self.head, "status": "success"},
            }
            for url in self.listed
        ]

    def fetch_pr_draft_state(self, **_where: object) -> DraftState:
        return DraftState.NOT_DRAFT

    def fetch_pr_message(self, **_where: object) -> PrMessage:
        return PrMessage(title=self.title, body=f"{self.title}\n\n## What\nThe thing.\n\n## Why\nIt broke.")


def our_merge_request_at(head: str, *listed: str) -> "AbstractContextManager[object]":
    """Our own merge requests *listed* at *head*, as every forge read of the review request sees them.

    Every overlay and the batch gate resolve :class:`OneHeadForge`, and the request's authorship reads the owner.
    """
    forge, stack = OneHeadForge(head, listed), ExitStack()
    stack.enter_context(patch("teatree.core.backend_factory.code_host_from_overlay", return_value=forge))
    stack.enter_context(
        patch("teatree.core.management.commands.review_request_post._owner_authorship", return_value=True)
    )
    return stack


class RubricFactory(DjangoModelFactory[Rubric]):
    class Meta:
        model = Rubric

    ticket = factory.SubFactory(TicketFactory)


class RubricCriterionFactory(DjangoModelFactory[RubricCriterion]):
    """A criterion row built directly via the ORM (bypassing the guarded factory).

    ``RubricCriterion.record_grade`` refuses an invalid grade; building directly lets
    a test construct one (maker grader / stale SHA / ungraded) and prove the done-gate
    refuses it independently of the record-time guard.
    """

    class Meta:
        model = RubricCriterion

    rubric = factory.SubFactory(RubricFactory)
    ordinal = factory.Sequence(int)
    text = factory.Sequence(lambda n: f"criterion {n}")
    status = RubricCriterion.Status.PENDING

    class Params:
        passed = factory.Trait(
            status=RubricCriterion.Status.PASS,
            grader_identity="cold-reviewer",
            reviewed_sha=_FORTY_HEX,
        )
        failed = factory.Trait(
            status=RubricCriterion.Status.FAIL,
            grader_identity="cold-reviewer",
            reviewed_sha=_FORTY_HEX,
        )


class ImplementedIssueMarkerFactory(DjangoModelFactory[ImplementedIssueMarker]):
    class Meta:
        model = ImplementedIssueMarker

    issue_url = factory.Sequence(lambda n: f"https://gitlab.com/souliane/teatree/-/issues/{n}")
    overlay = "t3-teatree"
    state = ImplementedIssueMarker.State.DISPATCHED
    head_sha = _FORTY_HEX

    class Params:
        ticket_created = factory.Trait(state=ImplementedIssueMarker.State.TICKET_CREATED)
        completed = factory.Trait(state=ImplementedIssueMarker.State.COMPLETED)
        abandoned = factory.Trait(state=ImplementedIssueMarker.State.ABANDONED)


class EvalRunRecordFactory(DjangoModelFactory[EvalRunRecord]):
    class Meta:
        model = EvalRunRecord

    model = "haiku"
    git_sha = _FORTY_HEX

    class Params:
        baseline = factory.Trait(is_baseline=True)


class EvalScenarioResultFactory(DjangoModelFactory[EvalScenarioResult]):
    class Meta:
        model = EvalScenarioResult

    run = factory.SubFactory(EvalRunRecordFactory)
    scenario_name = factory.Sequence(lambda n: f"scenario_{n}")
    model = "haiku"
    verdict = EvalVerdict.PASS
    score = 1.0
    trials = 1

    class Params:
        failing = factory.Trait(verdict=EvalVerdict.FAIL, score=0.0)
        was_skipped = factory.Trait(verdict=EvalVerdict.SKIP, score=0.0)


class WorktreeFactory(DjangoModelFactory[Worktree]):
    class Meta:
        model = Worktree

    ticket = factory.SubFactory(TicketFactory)
    overlay = "t3-teatree"
    repo_path = "souliane/teatree"
    branch = factory.Sequence(lambda n: f"feat/wt-{n}")
    state = Worktree.State.PROVISIONED


class SessionFactory(DjangoModelFactory[Session]):
    class Meta:
        model = Session

    ticket = factory.SubFactory(TicketFactory)
    overlay = "t3-teatree"
    agent_id = "coding"


class TaskFactory(DjangoModelFactory[Task]):
    class Meta:
        model = Task

    ticket = factory.SubFactory(TicketFactory)
    session = factory.SubFactory(SessionFactory)
    phase = "coding"
    status = Task.Status.PENDING


class TaskAttemptFactory(DjangoModelFactory[TaskAttempt]):
    """Backdate ``started_at`` (``auto_now_add``) with ``update()`` after build."""

    class Meta:
        model = TaskAttempt

    task = factory.SubFactory(TaskFactory)
    exit_code = 0
    iteration = 1


class PullRequestFactory(DjangoModelFactory[PullRequest]):
    class Meta:
        model = PullRequest

    ticket = factory.SubFactory(TicketFactory, shipped=True)
    overlay = "t3-teatree"
    url = factory.Sequence(lambda n: f"https://gitlab.com/souliane/teatree/-/merge_requests/{1000 + n}")
    repo = "souliane/teatree"
    iid = factory.Sequence(lambda n: str(1000 + n))
    state = PullRequest.State.OPEN


class IncomingEventFactory(DjangoModelFactory[IncomingEvent]):
    class Meta:
        model = IncomingEvent

    source = IncomingEvent.Source.SLACK
    actor = "U123"
    body = factory.Sequence(lambda n: f"event body {n}")
    idempotency_key = factory.Sequence(lambda n: f"evt-{n}")


class ReplyDispatchFactory(DjangoModelFactory[ReplyDispatch]):
    class Meta:
        model = ReplyDispatch

    event = factory.SubFactory(IncomingEventFactory)
    target_ref = "C123"
    action_name = "reply"
    idempotency_key = factory.Sequence(lambda n: f"disp-{n}")
    status = ReplyDispatch.Status.SENT

    class Params:
        dead = factory.Trait(status=ReplyDispatch.Status.DEAD_LETTER)


class OwnerGrantFactory(DjangoModelFactory[OwnerGrant]):
    class Meta:
        model = OwnerGrant

    quote = factory.Sequence(lambda n: f"go ahead with item {n}")
    source = "a recorded conversation"
    recorded_by = "tests"


class OwnerGrantUseFactory(DjangoModelFactory[OwnerGrantUse]):
    class Meta:
        model = OwnerGrantUse

    grant = factory.SubFactory(OwnerGrantFactory)
    gate = "tests-gate"
    actor = "tests"
    verified = True


def serialized_pr_spec(title: str = "feat: the feature", branch: str = "feat/orphan") -> SerializedPrSpec:
    """A ``PullRequestSpec`` in the shape ``PendingPullRequest.spec`` stores."""
    return SerializedPrSpec(
        repo="souliane/teatree",
        branch=branch,
        title=title,
        description="body",
        target_branch="",
        labels=[],
        assignee="",
        reviewers=[],
        draft=False,
    )
