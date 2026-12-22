import datetime as dt
import logging
from dataclasses import dataclass
from itertools import islice

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.colleague_actions import TICKET_NOTE
from teatree.core.issue_hygiene import NotePurpose, record_issue_note
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import shortened
from teatree.core.modelkit.question_card import MAX_LABEL_CHARS, MAX_OPTIONS, CardOption, QuestionCard
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.overlay_loader import get_overlay
from teatree.core.self_forge_identities import NOT_SELF_AUTHORED_REASON, ExternalIssueRefusedError
from teatree.forge_writes.factory_bot_authored import bot_authors
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice, RefusalKind
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.ticket_intake.factory_instance import FactoryInstance
from teatree.ticket_intake.factory_presence import issue_key
from teatree.utils.git_remote import gitlab_remote
from teatree.utils.url_slug import project_slug_from_ref
from teatree.visibility import stealth

logger = logging.getLogger(__name__)
NOTES_PER_PASS = 3
TICKET_NOTE_ACTION = TICKET_NOTE


def _routing_options(issue_url: str) -> tuple[CardOption, ...]:
    """One option for each routing label the issue's tracker declares."""
    key = issue_key(issue_url)
    trackers = declared_repos().trackers
    routes = next((tracker.routes for tracker in trackers if key and tracker.project_path == key[0]), ())
    options = [
        CardOption(
            shortened(label, MAX_LABEL_CHARS, whole_at=issue_url),
            "Add this label so the code repository it routes to receives the work.",
            recommended=index == 0,
        )
        for index, (label, _) in enumerate(routes[: MAX_OPTIONS - 2])
    ] or [CardOption("Declare a route", "Add a routing label to the tracker, then to the issue.", recommended=True)]
    if len(routes) > 1:
        options.append(CardOption("Several of them", "Add each routing label that applies to the work."))
    options.append(CardOption("Leave it out", "Remove the intake label, so this factory does not start the work."))
    return tuple(options)


@dataclass(frozen=True, slots=True)
class RefusalNoticeDelivery:
    host: CodeHostBackend
    overlay_name: str

    def deliver(self, now: dt.datetime) -> None:
        if self.overlay_name != FACTORY_OVERLAY or not colleague_action_allowed(TICKET_NOTE_ACTION, now):
            return
        settled = IntakeRefusalNotice.objects.settled_by_claim()
        settled_ids = set(settled.values_list("pk", flat=True))
        for row in settled.select_related("question"):
            if row.question is not None:
                row.question.mark_stale("registered and claimed", resolver_id="intake_refusal_settled")
        for row in IntakeRefusalNotice.objects.awaiting_card().exclude(pk__in=settled_ids):
            question, card = self._card(row, self._subject(row))
            row.record_card(question, card)
        if stealth():
            return
        for row in islice(IntakeRefusalNotice.objects.awaiting_comment().exclude(pk__in=settled_ids), NOTES_PER_PASS):
            self._comment(row)

    def _subject(self, row: IntakeRefusalNotice) -> CardSubject:
        try:
            title = str(self.host.get_issue(row.issue_url).get("title") or "")
        except Exception:
            logger.warning(
                "the title of %s was not read, so its card names it by its link", row.issue_url, exc_info=True
            )
            title = ""
        return issue_subject(row.issue_url, title)

    @staticmethod
    def _card(row: IntakeRefusalNotice, about: CardSubject) -> tuple[str, QuestionCard]:
        link = f"<{row.issue_url}|The labelled issue>"
        if row.kind == RefusalKind.UNREGISTERED_ASSIGNEE:
            question = "Should this assignee be registered to use the factory?"
            decision = AdminDecision.CREDENTIALS
            why = f"{link} is assigned to <https://gitlab.com/{row.subject}|an unregistered person>."
            options = (
                CardOption(
                    "Register them",
                    "I record that you want them registered; intake claims their work once the registry lists them.",
                    recommended=True,
                ),
                CardOption("Tell them to ask", "Keep access unchanged and ask the person to request registration."),
            )
        elif row.kind == RefusalKind.FOREIGN_LOOP_LABEL:
            question = "Which intake loop should handle this work?"
            decision = AdminDecision.ARCHITECTURE
            why = (
                f"{link} already has factory work in flight and also names another intake loop."
                if row.detail
                else f"{link} names both this factory and another intake loop."
            )
            options = (
                CardOption("This factory", "Remove the other loop label from the linked work.", recommended=True),
                CardOption(
                    "The other loop", "Remove this factory's intake label and settle any work already in flight."
                ),
            )
        else:
            question = "Which code repository should receive this work?"
            decision = AdminDecision.ARCHITECTURE
            why = f"{link} has none of the routing labels its tracker declares."
            options = _routing_options(row.issue_url)
        return question, QuestionCard(
            decision=decision,
            checked=("The issue is open and carries this factory's intake label.",),
            blocker="The intake rule refuses this issue until its access or routing is resolved.",
            why=why,
            options=options,
            about=about,
        )

    def _comment(self, row: IntakeRefusalNotice) -> None:
        config = get_overlay(FACTORY_OVERLAY).config
        if not bot_authors(gitlab_remote(project_slug_from_ref(row.issue_url)), config.gitlab_url):
            row.record_comment(refusal="project is not bot-authored")
            return
        admins = " or ".join(f"@{handle}" for handle in FactoryInstance.of(config).admins) or "an admin"
        marker = f"<!-- factory-intake-refusal:{row.pk} -->"
        content = (
            f"@{row.subject}: this factory works for registered operators only; ask {admins} to register you. {marker}"
        )
        try:
            existing = next(
                (
                    note
                    for note in self.host.list_issue_comments(issue_url=row.issue_url)
                    if marker in str(note.get("body", ""))
                ),
                None,
            )
            existing_id = existing.get("id") if existing is not None else None
            if isinstance(existing_id, int):
                row.record_comment(comment_id=existing_id)
                return
            outcome = record_issue_note(
                host=self.host, issue_url=row.issue_url, purpose=NotePurpose.STATUS, content=content
            )
        except ExternalIssueRefusedError as exc:
            if exc.reason == NOT_SELF_AUTHORED_REASON:
                row.record_comment(refusal=exc.reason)
            else:
                logger.warning("intake refusal note on %s: %s", row.issue_url, exc)
        except ForgeWriteRefusedError as exc:
            row.record_comment(refusal=str(exc))
        except Exception:
            logger.exception("intake refusal note on %s will retry", row.issue_url)
        else:
            row.record_comment(
                comment_id=outcome.comment_id,
                refusal="comment identifier unconfirmed" if not outcome.comment_id else "",
            )
