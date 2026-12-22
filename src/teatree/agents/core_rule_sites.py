"""The decision model asked, for the record, beside a rule that decides; each site reaches it by the resolver."""

import json
from collections.abc import Callable, Mapping

from teatree.agents.decision import Kind
from teatree.agents.decision_context import written_by
from teatree.agents.judge import observe
from teatree.agents.rule_questions import UNNAMED_FAILURE, RuleViews, failure_view, ticket_kind_view
from teatree.core.backend_protocols import PrReview, PrReviewComment
from teatree.core.merge.host_kind import pr_web_url_for_repo_slug, repository_web_url
from teatree.core.models import DeferredQuestion, Task, TaskAttempt, Ticket
from teatree.core.models.finding_standard import PLANNING_BASIS, Finding, FindingDict, asks_to_block
from teatree.core.models.newest_task import newest_of
from teatree.core.publishing.owner_words import recorded_owner_words
from teatree.core.review.comment_checks import (
    MIN_DISTINCT_FINDINGS,
    evidence_claim_phrase,
    inline_findings_count,
    references_project_chatter,
)
from teatree.core.review.completion_evidence import evidence_from_note
from teatree.core.review.outbound_wording import machinery_marked, machinery_refusal
from teatree.quality.falsifiable_criteria import is_absence_satisfied
from teatree.utils.unified_diff import added_lines


class ReviewRules:
    """The review-comment, wording and completion rules, each read beside the decision model."""

    @staticmethod
    def comments(review: PrReview, repository: str) -> None:
        """Each body of a review about to be posted on *repository*, as the comment checks read it."""
        writer = written_by(repositories=[repository])
        general = review.body.strip()
        for body in [body for body in (general, *(item.body for item in review.comments)) if body.strip()]:
            claims = "claims" if evidence_claim_phrase(body) else "no claim"
            observe(Kind.COMMENT_EVIDENCE_CLAIM, RuleViews.evidence_claim(body, writer), claims)
            chatter = "chatter" if references_project_chatter(body) else "technical"
            observe(Kind.COMMENT_CHATTER, RuleViews.chatter(body, writer), chatter)
        if general:
            several = "several" if inline_findings_count(general) >= MIN_DISTINCT_FINDINGS else "one"
            observe(Kind.COMMENT_GENERAL_INLINE, RuleViews.general_inline(general, writer), several)

    @staticmethod
    def blocker_anchor(comment: PrReviewComment, diff: str, repository: str, *, deferred: bool) -> None:
        """A blocking comment and the changed line it cites, as the TODO-anchor check read them."""
        cited = added_lines(diff).get(comment.line, "")
        view = RuleViews.blocker_deferred(comment.body, cited, written_by(repositories=[repository]))
        observe(Kind.COMMENT_BLOCKER_DEFERRED, view, "deferral blocker" if deferred else "other blocker")

    @staticmethod
    def machinery_term(text: str, slug: str, pr_url: str) -> None:
        """A finding that names the machinery, the name marked, as the wording check read it on *slug*."""
        marked = machinery_marked(text)
        if not marked:
            return
        named = "tool or process" if machinery_refusal(text, repo=slug) else "code reference"
        observe(Kind.COMMENT_MACHINERY, RuleViews.machinery(marked, written_by(repositories=[pr_url])), named)

    @staticmethod
    def owner_words(text: str, slug: str, *, reproduced: bool) -> None:
        """A text bound for *slug* beside the owner's recorded words kept as text, as the verbatim rule read it."""
        said = [words for words in recorded_owner_words() if isinstance(words, str)]
        if not said:
            return
        view = RuleViews.owner_words(text, said, written_by(repositories=[repository_web_url(slug)]))
        observe(Kind.OWNER_WORDS, view, "near verbatim" if reproduced else "own words")

    @staticmethod
    def finding_severity(findings_json: str, slug: str, pr_id: int) -> None:
        """Each finding asked as blocking, beside the rule that keeps or lowers it for the rationale it carries."""
        writer = written_by(repositories=[pr_web_url_for_repo_slug(slug, pr_id)])
        rows: list[FindingDict] = json.loads(findings_json)
        for row in rows:
            if not asks_to_block(row) or row.get("basis") == PLANNING_BASIS:
                continue
            asked, held = str(row.get("severity", "")), Finding.from_dict(row)
            kept = asks_to_block({"kind": held.kind}) and held.severity == asked
            given = {
                "basis": held.basis,
                "citation": held.citation,
                "reproduction": held.reproduction,
                "necessity": held.necessity,
                "scope": held.scope,
            }
            view = RuleViews.rationale(held.summary, asked, given, writer)
            observe(Kind.FINDING_RATIONALE, view, "supported" if kept else "too severe")

    @staticmethod
    def completion_claim(note: str, task_id: int) -> None:
        task = Task.objects.select_related("ticket").filter(pk=task_id).first()
        claims = "claims done" if evidence_from_note(note).asserts_outcome else "no claim"
        writer = written_by(repositories=WorkRules.repositories(task.ticket) if task is not None else ())
        observe(Kind.COMPLETION_CLAIM, RuleViews.completion(note, writer), claims)


class WorkRules:
    """The ticket, task and failure rules, each read beside the decision model."""

    @staticmethod
    def ticket_kind(ticket: Ticket, labels: list[str]) -> None:
        title = str(ticket.extra.get("issue_title", "")) if isinstance(ticket.extra, dict) else ""
        observe(Kind.TICKET_KIND, ticket_kind_view(title, labels, ticket.issue_url), ticket.kind == Ticket.Kind.FIX)

    @staticmethod
    def unnamed_failure(attempt: TaskAttempt) -> None:
        view = failure_view(attempt.error, WorkRules.repositories(attempt.task.ticket))
        observe(Kind.FAILURE_FAMILY, view, UNNAMED_FAILURE)

    @staticmethod
    def acceptance_criteria(criteria: list[str], ticket: Ticket) -> None:
        writer = written_by(repositories=WorkRules.repositories(ticket))
        for criterion in criteria:
            checkable = "not checkable" if is_absence_satisfied(criterion) else "checkable"
            observe(Kind.ACCEPTANCE_CRITERION, RuleViews.checkable(criterion, writer), checkable)

    @staticmethod
    def task_goal(reason: str, minted: Task, *, created: bool) -> None:
        """A proposed task beside the task its phase already holds, as the mint's twin rule read them."""
        existing = (
            newest_of(Task.objects.filter(ticket=minted.ticket, phase=minted.phase).exclude(pk=minted.pk))
            if created
            else minted
        )
        if existing is None:
            return
        held = (str(existing.status), existing.execution_reason)
        view = RuleViews.task_goal(minted.phase, reason, held, WorkRules.repositories(minted.ticket))
        observe(Kind.TASK_GOAL, view, "distinct" if created else "same")

    @staticmethod
    def repositories(ticket: Ticket) -> list[str]:
        return [url for url in (ticket.issue_url, *ticket.pull_requests.values_list("url", flat=True)) if url]


class CardRules:
    @staticmethod
    def precedent(card: DeferredQuestion, basis: DeferredQuestion) -> None:
        """A pending card beside the owner's earlier card whose answer the exact-repeat rule reuses for it."""
        observe(Kind.CARD_PRECEDENT, RuleViews.card_precedent(card, basis), "applies")


class RunRules:
    """A run's model tier and its shell commands, each read beside the decision model."""

    @staticmethod
    def execution_tier(task: Task, phase: str, tier: str) -> None:
        if (size := _SIZES.get(tier)) is None:
            return
        writer = written_by(repositories=WorkRules.repositories(task.ticket))
        observe(Kind.EXECUTION_TIER, RuleViews.execution_tier(phase, task.execution_reason, writer), size)

    @staticmethod
    def shell_permission(task: Task, command: str, verdict: str) -> None:
        if verdict == "deny":
            return
        writer = written_by(repositories=WorkRules.repositories(task.ticket))
        observe(Kind.SHELL_PERMISSION, RuleViews.shell_permission(command, writer), verdict)


_SIZES = {"cheap": "small", "balanced": "balanced", "frontier": "strongest"}

OBSERVERS: Mapping[str, Callable[..., None]] = {
    "ticket_kind": WorkRules.ticket_kind,
    "failure_family": WorkRules.unnamed_failure,
    "acceptance_criteria": WorkRules.acceptance_criteria,
    "task_goal": WorkRules.task_goal,
    "review_comments": ReviewRules.comments,
    "blocker_anchor": ReviewRules.blocker_anchor,
    "completion_claim": ReviewRules.completion_claim,
    "machinery_term": ReviewRules.machinery_term,
    "owner_words": ReviewRules.owner_words,
    "finding_severity": ReviewRules.finding_severity,
    "card_precedent": CardRules.precedent,
    "execution_tier": RunRules.execution_tier,
    "shell_permission": RunRules.shell_permission,
}
