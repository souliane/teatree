import re
from dataclasses import asdict
from pathlib import Path

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import shown_title
from teatree.core.modelkit.question_card import CardOption, QuestionCard, safe_card_title
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_card_subject import issue_subject, merge_request_subject
from teatree.core.models.question_actions import owner_declined
from teatree.hooks.gate_escape import EscapePolicy, policy_for
from teatree.utils.url_slug import pr_ref_from_url

_GATE_LABELS = {
    "out_of_band_merge": "a merge outside the normal route",
    "raw_review_post": "a review post outside the normal route",
    "raw_issue_write": "an issue write outside the normal route",
    "gate_bypass": "an action that switches a safety gate off",
}
_WEB_LINK = re.compile(r"https?://[^\s<>|()]+")


def _subject(scope: EscapeScope) -> CardSubject:
    """The merge request or issue the blocked command is for, named in its reason or command; else the gate."""
    for found in _WEB_LINK.finditer(f"{scope.reason} {scope.excerpt}"):
        url = found.group(0).rstrip(".,;:")
        if (ref := pr_ref_from_url(url)) is not None:
            named = merge_request_subject(url)
            return named if named.title else CardSubject.merge_request(url, f"Merge request {ref.pr_id} in {ref.slug}")
        return issue_subject(url, url.split("://", 1)[-1])
    return CardSubject.factory(f"One exception for {_GATE_LABELS[scope.gate]}")


def _project(scope: EscapeScope) -> str:
    return safe_card_title(Path(scope.subject).name, "its project")


def _escape_action(scope: EscapeScope) -> ActionRequest:
    return ActionRequest(kind=OwnerActionKind.ESCAPE, target=scope.gate, binding=scope.binding(), scope=asdict(scope))


def owner_declined_escape(scope: EscapeScope) -> bool:
    """Whether the owner already declined the exception for exactly *scope*, so asking again would re-ask them."""
    answered = DeferredQuestion.objects.filter(
        dedupe_marker=action_marker(_escape_action(scope)), answered_at__isnull=False
    )
    return any(owner_declined(row) for row in answered)


def request_owner_escape(scope: EscapeScope) -> DeferredQuestion:
    if policy_for(scope.gate) is not EscapePolicy.HUMAN_ONLY:
        message = "Only a human-only gate can request owner approval; a recorded owner grant passes any other"
        raise ValueError(message)
    action = _escape_action(scope)
    question = f"Should I allow one exception for {_GATE_LABELS[scope.gate]}?"
    card = QuestionCard(
        decision=AdminDecision.CREDENTIALS,
        checked=(
            "The gate blocked one specific action.",
            "A matching approval expires after one hour.",
            "The action is still blocked until the audit is written.",
        ),
        blocker="Only the owner may approve this exception.",
        why=f"The gate stopped this one command of the agent in {_project(scope)}.",
        quoted=shown_title(scope.reason),
        options=(
            CardOption("Approve", "Lets this one command run once.", recommended=True),
            CardOption("Decline", "Keep the action blocked."),
        ),
        action=action,
        about=_subject(scope),
    )
    row = DeferredQuestion.record(
        question,
        dedupe_marker=action_marker(action),
        session_id=scope.session_id,
        tool_use_id=scope.call_id,
        card=card,
    )
    if not row.is_pending:
        message = "The owner question could not be queued"
        raise ValueError(message)
    return row
