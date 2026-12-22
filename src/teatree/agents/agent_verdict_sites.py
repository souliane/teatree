"""The decision model asked, for the record, beside a verdict an agent run returned; the run's verdict keeps deciding.

Each view carries the input its question names, never the verdict the run returned.
"""

from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from typing import TYPE_CHECKING, cast

from teatree.agents.core_rule_sites import WorkRules
from teatree.agents.decision import Kind, endpoint
from teatree.agents.decision_context import written_by
from teatree.agents.judge import observe
from teatree.agents.result_payloads import recommendation_issue_url, triage_verdict
from teatree.agents.rule_questions import RuleViews, criterion_view
from teatree.agents.ticket_assessing_phase_block import fact_addresses, given_facts
from teatree.core.intake.ticket_assessment import (
    RECOMMENDED,
    Assessment,
    Recommendation,
    assessment_request_for,
    requested_peers,
)
from teatree.core.models import Task
from teatree.core.models.critic_verdict import CriticItemVerdict
from teatree.core.models.ticket_wanted_record import ALREADY_DONE
from teatree.core.review.critic_rubric import DEFAULT_TRANSITION
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.core.telemetry.decision_record import Source

if TYPE_CHECKING:
    from teatree.core.intake.ticket_assessment_facts import AssessmentFacts

_TRIAGED = {"keep": "keep", "close": "close", "needs_info": "needs info"}
_STARTS = {Recommendation.START: "start", Recommendation.WAIT: "wait", Recommendation.NEEDS_ANSWER: "ask the owner"}
_PROBLEMS = {
    "duplication": "duplication",
    "deferred": "silent deferral",
    "ignored_input": "ignored input",
    "unenforced_guarantee": "unenforced promise",
}


def _while_on[**P](observer: Callable[P, None]) -> Callable[P, None]:
    @wraps(observer)
    def gated(*args: P.args, **kwargs: P.kwargs) -> None:
        if endpoint() is not None:
            observer(*args, **kwargs)

    return gated


class AgentVerdicts:
    @staticmethod
    @_while_on
    def backlog_triage(brief: str, recommendations: Sequence[object]) -> None:
        """Each assessed issue as the brief listed it to the run: its address, title and labels."""
        for item in recommendations:
            url = recommendation_issue_url(item)
            chosen = _TRIAGED.get(triage_verdict(item))
            if not url or chosen is None:
                continue
            listed = next((line for line in brief.splitlines() if line.startswith(f"- {url} |")), f"- {url}")
            view = RuleViews.backlog(listed, written_by(repositories=[url]))
            observe(Kind.BACKLOG_TRIAGE, view, chosen, used=Source.LLM)

    @staticmethod
    @_while_on
    def ticket_start(task: Task, returned: Mapping[str, object]) -> None:
        """The facts the ticket's check was given, beside the recommendation its verdict makes."""
        request = assessment_request_for(task)
        facts = request.get("facts")
        word = Assessment.returned_word(returned)
        recommended = RECOMMENDED.get(word)
        chosen = "already done" if word == ALREADY_DONE else _STARTS.get(recommended) if recommended else None
        if not isinstance(facts, dict) or chosen is None:
            return
        addresses = fact_addresses(cast("AssessmentFacts", facts), requested_peers(request))
        view = RuleViews.ticket_start(given_facts(request), written_by(repositories=addresses))
        observe(Kind.TICKET_START, view, chosen, used=Source.LLM)

    @staticmethod
    @_while_on
    def critic_items(task: Task, result: Mapping[str, object]) -> None:
        """Each delivery critic item that names a problem, as the finding the critic cited for it."""
        dispatch = task.critic_dispatches.select_related("ticket").first()
        envelope = result.get("critic_verdict")
        if dispatch is None or dispatch.transition != DEFAULT_TRANSITION or not isinstance(envelope, Mapping):
            return
        items = envelope.get("items")
        raws = [raw for raw in items if isinstance(raw, dict)] if isinstance(items, list) else []
        writer = written_by(repositories=WorkRules.repositories(dispatch.ticket))
        for item in map(CriticItemVerdict.coerce, raws):
            problem = _PROBLEMS.get(item.slug)
            found = {CriticItemVerdict.FAIL: problem, CriticItemVerdict.OK: "no problem"}.get(item.status)
            if problem is None or found is None:
                continue
            points = [(point.citation, point.summary) for point in item.points]
            observe(Kind.CRITIC_ITEM, RuleViews.critic(item.citation, points, writer), found, used=Source.LLM)

    @staticmethod
    @_while_on
    def repeat_work(request: str, readings: Sequence[tuple[str, str]], *, sender: str, delivered: bool) -> None:
        """An ask and each (merge request or "", line) its restate read back, beside the claim that it is delivered.

        The run names the references, so a merge request outside the owner's namespace is left out.
        """
        evidence = [line for theirs, line in readings if not theirs or MergeRequestAuthor.namespace_is_ours(theirs)]
        if not evidence:
            return
        view = RuleViews.repeat_work(request, evidence, written_by(sender=sender))
        observe(Kind.REPEAT_WORK_DELIVERED, view, "delivered" if delivered else "not delivered", used=Source.LLM)

    @staticmethod
    def eval_criterion(criterion: str, excerpt: str, *, passed: bool) -> None:
        """A rubric of one of teatree's own scenarios and the run excerpt it graded."""
        observe(Kind.EVAL_CRITERION, criterion_view(criterion, excerpt), "pass" if passed else "fail", used=Source.LLM)
