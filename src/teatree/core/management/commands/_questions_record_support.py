"""What ``questions record`` needs besides the row it writes: its options, its subject and the coordinator hand-off."""

from dataclasses import dataclass

from asgiref.sync import async_to_sync
from django.core.management.base import OutputWrapper

from teatree.agents.coordinator_escalation import asking_task, escalate
from teatree.agents.live_mailbox_client import MailboxClient, MailboxError
from teatree.core.answering.earlier_answers import earlier_answer_problem
from teatree.core.answering.escalation import DEADLINE_MINUTES, EscalationRefusedError
from teatree.core.answering.record_settling import settle_before_recording
from teatree.core.asking.ladder import ask, record_internal
from teatree.core.escalation.raise_card import hold_task_card
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import (
    ADMIN_RAISABLE_DECISIONS,
    OWNER_QUESTION_ROUTE,
    PLANNING_MARKER,
    TARGET_NAMING_DECISIONS,
    AdminDecision,
)
from teatree.core.modelkit.plain_sentence import fitted_card
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Task
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.core.models.owner_card_recording import MISSING_SUBJECT, OVERLAY_KEY, card_with_subject
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.models.question_text import question_fingerprint
from teatree.core.models.session import Session
from teatree.core.models.ticket import Ticket
from teatree.types import card_kind, card_marker
from teatree.utils.url_slug import pr_ref_from_url

_REFUSED = 2
_NO_SUBJECT = (
    "the card names no subject: pass --subject-url <its link> --subject-title '<its title>', "
    "or --subject-title alone for a factory matter"
)
_NO_TARGET = (
    f"{_NO_SUBJECT}; a card that asks for a permission or a post names the issue or merge request it is for, "
    "never your own ticket by default"
)


def parsed_options(options_json: str, stderr: OutputWrapper) -> tuple[CardOption, ...]:
    options = CardOption.parse_all(options_json)
    if options_json and not options:
        stderr.write("--options must be a JSON list of {label, description, recommended}")
        raise SystemExit(_REFUSED)
    return options


def recorded_marker(
    question: str, decision: str, kind: AdminDecision | None, dedupe_marker: str, stderr: OutputWrapper
) -> str:
    """The marker the row records under; a kind no admin is asked about is refused, an empty one is defaulted."""
    if decision and (kind is None or card_kind(dedupe_marker, kind) is None):
        stderr.write(
            f"{decision!r} is not a kind an admin is asked about: decide it yourself, "
            f"or use one of {', '.join(ADMIN_RAISABLE_DECISIONS)}"
        )
        raise SystemExit(_REFUSED)
    if kind is not None and not dedupe_marker:
        return card_marker(kind, question_fingerprint(question))
    return dedupe_marker


def named_subject(url: str, title: str, *, head: str = "") -> CardSubject | None:
    """What the ``--subject-*`` options name; ``None`` leaves the subject to the invoking ticket."""
    if url.strip():
        if pr_ref_from_url(url) is not None:
            return CardSubject.merge_request(url, title, head=head.strip().lower())
        return issue_subject(url, title)
    return CardSubject.factory(title) if title.strip() else None


def hand_to_coordinator(need: str, stderr: OutputWrapper) -> str:
    client = MailboxClient.from_env()
    if client is None:
        stderr.write("a need for the coordinator travels over a running task's mailbox; this process has none")
        raise SystemExit(_REFUSED)
    try:
        receipt = async_to_sync(escalate)(client, kind=AdminDecision.PRODUCT_SCOPE.value, message=need)
    except (EscalationRefusedError, MailboxError) as exc:
        stderr.write(str(exc))
        raise SystemExit(_REFUSED) from exc
    return (
        f"sent to the coordinator as request #{receipt['request_id']} ({receipt['delivery']}); "
        f"no owner card was raised. The answer comes to your mailbox; "
        f"unanswered after {receipt['deadline_minutes']} minutes, this task fails."
    )


def _running_task() -> Task | None:
    """The one running task this process speaks for, when its mailbox says so and its phase may escalate."""
    client = MailboxClient.from_env()
    if client is None:
        return None
    try:
        return asking_task(async_to_sync(client.self_identity)())
    except (EscalationRefusedError, MailboxError, OSError, RuntimeError, ValueError):
        return None


def held_receipt(question: str, card: QuestionCard, dedupe_marker: str) -> str:
    """The receipt when a running task's *card* now waits for the coordinator, else an empty string."""
    task = _running_task()
    if task is None or dedupe_marker.startswith(PLANNING_MARKER):
        return ""
    if not hold_task_card(task, question, card, dedupe_marker=dedupe_marker):
        return ""
    return (
        "sent to the coordinator first; no owner card was raised yet. "
        f"Unanswered after {DEADLINE_MINUTES} minutes, your card reaches the owner as you wrote it."
    )


@dataclass(frozen=True, slots=True)
class QuestionRecorder:
    ticket: Ticket | None
    stderr: OutputWrapper

    def _refuse_unnamed_target(self, card: QuestionCard) -> None:
        """A card asking for a permission or a post names its item itself, before any subject is taken from a ticket."""
        if card.about is None and card.decision in TARGET_NAMING_DECISIONS:
            self.stderr.write(f"{_NO_TARGET}. {OWNER_QUESTION_ROUTE}")
            raise SystemExit(_REFUSED)

    def record(self, question: str, card: QuestionCard | None, options_json: str, dedupe_marker: str) -> str:
        if card is not None:
            self._refuse_unnamed_target(card)
            card = fitted_card(card_with_subject(card, self.ticket))
        if card is not None and (
            problem := earlier_answer_problem(self.ticket.pk if self.ticket else None, card, question, dedupe_marker)
        ):
            self.stderr.write(f"{problem}. {OWNER_QUESTION_ROUTE}")
            raise SystemExit(2)
        try:
            session = (
                Session.objects.filter(ticket=self.ticket).order_by("-started_at", "-pk").first()
                if self.ticket is not None
                else None
            )
            if card is not None and (
                receipt := settle_before_recording(question, card, dedupe_marker, session)
                or held_receipt(question, card, dedupe_marker)
            ):
                return receipt
            if card is None:
                row = record_internal(
                    question,
                    dedupe_marker=dedupe_marker,
                    fields={"options_json": options_json, "task_session": session},
                )
            else:
                asked = ask(
                    question,
                    card=card,
                    marker=dedupe_marker,
                    options_json=options_json,
                    task_session=session,
                    private_context={OVERLAY_KEY: self.ticket.overlay} if self.ticket is not None else None,
                    composed=True,
                )
                row = asked.row
        except DeferredQuestionError as exc:
            refusal = str(exc).replace(MISSING_SUBJECT, _NO_SUBJECT)
            self.stderr.write(f"{refusal}. {OWNER_QUESTION_ROUTE}" if card else refusal)
            raise SystemExit(2) from exc
        if card is None:
            return f"recorded #{row.pk} internal, not sent to the owner; decide it yourself. {OWNER_QUESTION_ROUTE}"
        if row.answered_at is not None:
            return f"#{row.pk} is answered and not sent to the owner: {row.answer_text}"
        if row.dismissed_at is not None:
            return f"#{row.pk} was already dismissed: {row.dismissed_reason}"
        return f"recorded #{row.pk}."
