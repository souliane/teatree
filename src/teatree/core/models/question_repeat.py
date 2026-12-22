"""A card already decided is not asked again: the earlier answer or dismissal settles the repeat at record."""

import dataclasses
import importlib
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.modelkit.answer_text import stops_here
from teatree.core.modelkit.owner_decision import DIFFERS_PREFIX, HELD_PR_MARKER_PREFIX, admin_kept_decision
from teatree.core.modelkit.question_card import MAX_CHECKED_FACTS, CardOption, QuestionCard, internal_shorthand
from teatree.core.models.question_actions import COORDINATED_AUDIT_ACTION, RELEASED_MARKER_PREFIX, is_action_question
from teatree.core.models.question_subject import dismissed_by_a_person
from teatree.core.models.question_text import FOLDED_INTO, question_fingerprint

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit

logger = logging.getLogger(__name__)

#: How long an owner's answer keeps settling cards with the same repeat key.
REPEAT_WINDOW = timedelta(days=14)
#: How many times one answer is applied again before the owner is asked, with the count, whether it still holds.
MAX_REUSES = 2
REUSE_RESOLVER_PREFIX = "fingerprint:"


def _ticket_id(row: "DeferredQuestion") -> int | None:
    if row.parked_task is not None:
        return row.parked_task.ticket_id
    return row.task_session.ticket_id if row.task_session is not None else None


def _same_key(row: "DeferredQuestion", card: QuestionCard) -> "QuerySet[DeferredQuestion] | None":
    """Earlier owner cards of *row*'s ticket (or, ticket-less, its producer) with the same kind and options."""
    model = type(row)
    if (ticket_id := _ticket_id(row)) is not None:
        scope = Q(parked_task__ticket_id=ticket_id) | Q(task_session__ticket_id=ticket_id)
    elif row.dedupe_marker:
        scope = Q(dedupe_marker=row.dedupe_marker)
    else:
        return None
    return (
        model.objects.filter(
            scope,
            audience=model.Audience.ADMIN_QUESTION,
            evidence__decision=card.decision.value,
            options_hash=row.options_hash,
        )
        .exclude(pk=row.pk)
        .exclude(evidence__has_key="action")
        .exclude(dedupe_marker__startswith=RELEASED_MARKER_PREFIX)
        .order_by("-pk")
    )


def _same_card(row: "DeferredQuestion", card: QuestionCard, earlier: "DeferredQuestion") -> bool:
    earlier_card = QuestionCard.from_row(earlier.evidence, earlier.options_json) if earlier.evidence else None
    return earlier_card is not None and decision_identity(earlier, earlier_card) == decision_identity(row, card)


def decision_identity(row: "DeferredQuestion", card: QuestionCard) -> tuple[object, ...]:
    subject = (card.subject_key(), card.about.head if card.about is not None else "")
    facts = (
        (card.repeat_key, json.dumps(dict(card.material), sort_keys=True))
        if card.repeat_key and card.material
        else (question_fingerprint(row.question), card.checked, card.quoted)
    )
    return card.decision, subject, facts, tuple(card.options), row.options_hash, card.allows_gate, card.command


def reconcile_folded_answers(model: "type[DeferredQuestion]") -> None:
    aliases = model.objects.filter(evidence__has_key=FOLDED_INTO, answered_at__isnull=True)
    for pk in aliases.values_list("pk", flat=True).iterator():
        try:
            with transaction.atomic():
                alias = aliases.select_for_update().get(pk=pk)
                basis = model.objects.filter(pk=alias.evidence[FOLDED_INTO], answered_at__isnull=False).first()
                if basis is not None:
                    _pass_folded_answer(alias, basis)
        except model.DoesNotExist:
            continue
        except DatabaseError:
            logger.warning("Could not pass the answer to folded question %s", pk, exc_info=True)


def _resolver_of(audit: "DeferredQuestionAudit | None") -> str:
    from teatree.core.models.acting_admin import resolver_of

    return resolver_of(audit)


def _pass_folded_answer(alias: "DeferredQuestion", basis: "DeferredQuestion") -> None:
    alias.answer_text, alias.answered_at, alias.resolved_via = basis.answer_text, basis.answered_at, basis.resolved_via
    alias.dismissed_at, alias.dismissed_reason = None, ""
    if "delegated" in basis.evidence:
        alias.evidence["delegated"] = basis.evidence["delegated"]
    alias.save(
        update_fields=["answer_text", "answered_at", "resolved_via", "dismissed_at", "dismissed_reason", "evidence"]
    )
    audit = basis.audits.filter(action="answered").order_by("-pk").first()
    alias.audits.create(
        action="answered",
        answer_text=basis.answer_text,
        note=f"Answer to question {basis.pk}",
        resolver_id=_resolver_of(audit),
    )
    if alias.parked_task_id is not None and alias.parked_task_id != basis.parked_task_id:
        handoff = importlib.import_module("teatree.core.models.task_handoff")
        if not handoff.resume_folded_waiter(alias, alias.parked_task):
            transaction.set_rollback(True)


def _always_asked(row: "DeferredQuestion", card: QuestionCard) -> bool:
    return (
        is_action_question(row)
        or admin_kept_decision(card.decision)
        or row.dedupe_marker.startswith(HELD_PR_MARKER_PREFIX)
        or card.why.strip().startswith(DIFFERS_PREFIX)
        or card.names_rules_file(row.question)
    )


def _named_option(answer: str, options_json: str) -> str:
    """The option label *answer* picks (its leading words, any case), or ``""`` for a free-text reply."""
    words = " ".join(answer.lower().split())
    labels = [option.label for option in CardOption.parse_all(options_json)]
    return next((label for label in labels if words == label.lower() or words.startswith(f"{label.lower()} ")), "")


@dataclasses.dataclass(frozen=True, slots=True)
class PriorDecision:
    """The owner's newest answer to a card with the same repeat key, and what makes it stale for a new card."""

    basis: "DeferredQuestion"
    answer: str
    reuses: int
    changed: tuple[str, ...]

    @property
    def reusable(self) -> bool:
        return not self.changed and self.reuses < MAX_REUSES

    def context(self) -> str:
        """One plain sentence for the new card: the earlier answer, and why it is asked again anyway."""
        answered = self.basis.answered_at
        said = f"On {timezone.localtime(answered):%d %b at %H:%M} you answered {self.answer!r} to the same question"
        if self.changed:
            return f"{said}; since then {'; '.join(self.changed)}."
        return f"{said}; it was applied {self.reuses + 1} times and the ticket stopped the same way each time."


def prior_decision(card: QuestionCard, options_hash: str, *, exclude_pk: int | None = None) -> PriorDecision | None:
    """The owner's newest option answer, within :data:`REPEAT_WINDOW`, to a card with *card*'s repeat key."""
    from teatree.core.models.deferred_question import DeferredQuestion

    if not card.repeat_key or not card.material:
        return None
    answered = (
        DeferredQuestion.objects.filter(
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence__repeat_key=card.repeat_key,
            evidence__decision=card.decision.value,
            options_hash=options_hash,
            created_at__gte=timezone.now() - REPEAT_WINDOW,
            answered_at__isnull=False,
            resolved_via__in=DeferredQuestion.OWNER_CHANNELS,
        )
        .exclude(pk=exclude_pk)
        .order_by("-pk")
    )
    for basis in answered:
        if answer := _named_option(basis.answer_text, basis.options_json):
            return PriorDecision(basis, answer, _reuses(basis), _changes(basis, card.material))
    return None


def _reuses(basis: "DeferredQuestion") -> int:
    return basis.audits.model.objects.filter(resolver_id=f"{REUSE_RESOLVER_PREFIX}{basis.pk}").count()


def dismissal_stands(
    earlier: "DeferredQuestion | None", material: tuple[tuple[str, str], ...], *, complete: bool = True
) -> bool:
    """Whether a person dismissed *earlier* on the same *material* facts; an incomplete read cannot show a change."""
    if earlier is None or not dismissed_by_a_person(earlier):
        return False
    return not complete or (bool(material) and not _changes(earlier, material))


def _changes(basis: "DeferredQuestion", material: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    stored = basis.evidence.get("material") if isinstance(basis.evidence, dict) else None
    before = {str(name): str(value) for name, value in stored.items()} if isinstance(stored, dict) else {}
    now = dict(material)
    return tuple(
        _change(name, before.get(name, ""), now.get(name, ""))
        for name in dict.fromkeys([*now, *before])
        if before.get(name, "") != now.get(name, "")
    )


def _change(name: str, before: str, now: str) -> str:
    """The change in plain words; a value that is no plain word (a hash, an id) is only said to differ."""
    if internal_shorthand(f"{before} {now}"):
        return f"the {name} is a different one"
    return f"the {name} changed from {before or 'nothing'} to {now or 'nothing'}"


def with_prior_context(card: QuestionCard, options_hash: str, question: str) -> QuestionCard:
    """*card* quoting the owner's earlier answer and what changed since, when that answer does not settle it.

    The quote leads the checked facts, which the card composer words the card from, and the why sentence, which
    the composer keeps for such a card; a why that would break the card's limits leaves the original why.
    """
    prior = prior_decision(card, options_hash)
    if prior is None or prior.reusable:
        return card
    context = prior.context()
    quoted = dataclasses.replace(card, checked=(context, *card.checked)[:MAX_CHECKED_FACTS])
    if quoted.problems(question):
        logger.warning("owner question %r: the earlier answer could not be quoted on it", question[:60])
        return card
    differs = dataclasses.replace(quoted, why=f"{DIFFERS_PREFIX} {context}")
    if not differs.problems(question):
        return differs
    # On a repeat the earlier answer matters more than the failure quote, which the checked facts still carry.
    unquoted = dataclasses.replace(differs, quoted="")
    return quoted if unquoted.problems(question) else unquoted


def repeat_basis(row: "DeferredQuestion", card: QuestionCard) -> "DeferredQuestion | None":
    """The newest earlier card *row* repeats that the owner answered on their channel or dismissed themselves.

    A card with a repeat key and material facts is matched on those, never on its wording: the facts a model words
    differ between two asks of one decision (a time, a phrasing), while the ticket and its failure do not.
    """
    if _always_asked(row, card):
        return None
    if card.repeat_key and card.material:
        prior = prior_decision(card, row.options_hash, exclude_pk=row.pk)
        return prior.basis if prior is not None and prior.reusable else None
    if (earlier := _same_key(row, card)) is None:
        return None
    model = type(row)
    decided = Q(answered_at__isnull=False, resolved_via__in=model.OWNER_CHANNELS) & ~Q(answer_text="")
    dismissed = Q(dismissed_at__isnull=False, resolved_via=model.ResolvedVia.LOCAL)
    return next((basis for basis in earlier.filter(decided | dismissed) if _same_card(row, card, basis)), None)


def _reuse_note(basis: "DeferredQuestion", card: QuestionCard) -> str:
    if not card.material:
        return f"The owner answered the same card as question {basis.pk}"
    unchanged = ", ".join(f"{name} {value}" for name, value in card.material)
    return (
        f"Not asked again: the owner answered question {basis.pk} with {basis.answer_text.strip()!r} "
        f"and nothing material changed since ({unchanged})"
    )


def _answer_from(row: "DeferredQuestion", basis: "DeferredQuestion", card: QuestionCard) -> None:
    from teatree.core.models.answer_resumes import resume_as_the_answer_lands

    with transaction.atomic():
        answer = (_named_option(basis.answer_text, basis.options_json) if card.material else "") or basis.answer_text
        resolved = row.apply_answer(answer, resolved_via=type(row).ResolvedVia.AGENT)
        if resolved is None:
            return
        resolved.audits.create(
            action=COORDINATED_AUDIT_ACTION,
            answer_text=answer,
            note=_reuse_note(basis, card),
            resolver_id=f"{REUSE_RESOLVER_PREFIX}{basis.pk}",
        )
        if not stops_here(answer):
            resume_as_the_answer_lands(resolved, answer=basis.answer_text)


def reused_basis(row: "DeferredQuestion") -> "DeferredQuestion | None":
    """The earlier card whose answer this ladder copied onto *row*; None when *row* was answered on its own."""
    audit = row.audits.filter(resolver_id__startswith=REUSE_RESOLVER_PREFIX).order_by("-pk").first()
    basis_pk = _resolver_of(audit).removeprefix(REUSE_RESOLVER_PREFIX)
    return type(row).objects.filter(pk=basis_pk).first() if basis_pk.isdigit() else None


def settle_repeat(row: "DeferredQuestion", card: QuestionCard) -> None:
    """Answer *row* with the owner's earlier answer to the same card, or record it dismissed like the earlier one."""
    if (basis := repeat_basis(row, card)) is None:
        return
    if basis.dismissed_at is not None:
        reason = f"The same card was dismissed as question {basis.pk}: {basis.dismissed_reason}"
        row.mark_stale(reason, resolver_id=f"fingerprint:{basis.pk}")
        return
    try:
        _answer_from(row, basis, card)
    except DatabaseError:
        logger.warning(
            "Could not answer question %s from question %s; it stays pending", row.pk, basis.pk, exc_info=True
        )
    row.refresh_from_db()
