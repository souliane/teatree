"""Which merge-critic items remain unmet after recorded verdicts and per-ticket waivers.

A merge item that keeps failing after repeated rounds can be accepted by the owner instead of
spending another round. The waiver is keyed by the registry slug, so only ``llm_items("merge")``
(``test_value``, ``cleanliness``) qualify; a deterministic, security or leak gate is never waivable.
It outlives heads: it covers the ticket, not one shipped tree.
"""

from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.core.modelkit.card_option import Recommendation
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker, read_action
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard, match_action_option, safe_card_title
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_text import BUTTON_ANSWER_NOTE
from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.core.models.ticket import Ticket
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.review.critic_rubric import _MERGE_TRANSITION, llm_items

if TYPE_CHECKING:
    from teatree.core.models.critic_verdict import CriticVerdict

_WAIVERS_KEY = "merge_item_waivers"


class MergeItemWaiverError(ValueError):
    """A merge-item waiver was refused."""


def _validated_item(slug: str, reason: str) -> str:
    slug = slug.strip()
    item_slugs = [item.slug for item in llm_items(_MERGE_TRANSITION)]
    if slug not in item_slugs:
        msg = f"{slug!r} is not an LLM merge item ({', '.join(item_slugs)}); no other gate can be waived"
        raise MergeItemWaiverError(msg)
    if not reason.strip():
        msg = "a non-empty waiver reason is required"
        raise MergeItemWaiverError(msg)
    return slug


def request_merge_item_waiver(ticket: Ticket, *, slug: str, reason: str) -> DeferredQuestion:
    """Queue the owner decision that can authorize one item waiver."""
    from teatree.core.models.owner_card_subject import ticket_subject

    slug = _validated_item(slug, reason)
    label = slug.replace("_", " ")
    action = ActionRequest(
        kind=OwnerActionKind.MERGE_ITEM_WAIVER, target=str(ticket.pk), binding=slug, note=reason.strip()
    )
    about = ticket_subject(ticket)
    question = f"Should I accept the merge critic's {label} finding for {safe_card_title(about.title, 'this ticket')}?"
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(
            f"Only the {label} assessment would be waived for this ticket.",
            "Deterministic, security and leak checks remain required.",
        ),
        blocker="Only the owner can accept this assessment.",
        why="The merge critic's assessment has not passed after repeated rounds.",
        options=(
            CardOption("Accept", "Record this item waiver and its reason.", recommended=True),
            CardOption("Keep", "The merge critic must pass this item."),
        ),
        action=action,
        about=about,
    ).with_quote(question, reason)
    return DeferredQuestion.record(question, dedupe_marker=action_marker(action), card=card)


def _owner_answer(row: DeferredQuestion, ticket: Ticket, slug: str, reason: str) -> str:
    action = read_action(row.evidence)
    answer = DeferredQuestionAudit.objects.owner_answer(row)
    option = match_action_option(row.options_json, row.answer_text)
    scope_matches = (
        action is not None
        and action["kind"] == OwnerActionKind.MERGE_ITEM_WAIVER
        and action["target"] == str(ticket.pk)
        and action["binding"] == slug
        and action.get("note") == reason.strip()
    )
    provenance_matches = (
        answer is not None
        and answer.note == BUTTON_ANSWER_NOTE
        and bool(acting_admin_for(row))
        and row.answered_by_an_admin
    )
    if not (
        scope_matches
        and provenance_matches
        and action is not None
        and row.dedupe_marker == action_marker(action)
        and Recommendation.of(row.options_json).picks(option)
    ):
        msg = "a matching owner button answer is required to waive this item"
        raise MergeItemWaiverError(msg)
    return acting_admin_for(row)


def waive_merge_item(
    ticket: Ticket, *, slug: str, waived_by: str, reason: str, owner_question: DeferredQuestion | None = None
) -> dict[str, str]:
    """Record the owner's waiver of *slug* on *ticket*; a repeat for the same item keeps the first."""
    slug = _validated_item(slug, reason)
    identity = waived_by.strip()
    if not identity or is_non_reviewer_role(identity):
        msg = "an owner identity is required; the maker, coding-agent and loop role identities cannot waive an item"
        raise MergeItemWaiverError(msg)
    with transaction.atomic():
        if owner_question is None:
            msg = "a matching owner button answer is required to waive this item"
            raise MergeItemWaiverError(msg)
        row = DeferredQuestion.objects.select_for_update().get(pk=owner_question.pk)
        if identity != _owner_answer(row, ticket, slug, reason):
            msg = "the waiver identity does not match the owner's answer"
            raise MergeItemWaiverError(msg)
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if existing := (locked.extra.get(_WAIVERS_KEY) or {}).get(slug):
            ticket.extra = locked.extra
            return existing
        waiver = {"waived_by": identity, "waived_at": timezone.now().isoformat(), "reason": reason.strip()}
        ticket.merge_extra(merge_into_dicts={_WAIVERS_KEY: {slug: waiver}})
        return waiver


def waived_merge_items(ticket: Ticket) -> frozenset[str]:
    return frozenset(slug for slug, waiver in (ticket.extra.get(_WAIVERS_KEY) or {}).items() if waiver)


def unmet_items(verdict: "CriticVerdict") -> list[str]:
    """Merge rubric slugs the *verdict* does not affirmatively PASS (the anti-vacuity floor).

    An unwaived slug is met only by an OK item WITH a citation
    (``CriticItemVerdict.coerce`` downgrades an uncited pass to
    ``instrumentation_gap``). A FAIL, an uncited pass, OR an OMITTED item is unmet
    unless the owner waived it for the ticket.
    """
    passed = {item.slug for item in verdict.item_verdicts() if item.status == item.OK and item.verified}
    passed |= waived_merge_items(verdict.ticket)
    hooks = (overlay.waived_critic_items for overlay in get_all_overlays().values())
    waived_critic_items = next((hook for hook in hooks if hook is not None), None)
    if waived_critic_items is not None:
        passed |= waived_critic_items(verdict.ticket)
    return [item.slug for item in llm_items(_MERGE_TRANSITION) if item.slug not in passed]
