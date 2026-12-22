"""An admin can release the exact call a coordinator held, to its continuation once."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from teatree.agents.data_fence import data_rule, fenced
from teatree.core.answering.card_order import settle_as_order
from teatree.core.asking.decision_markers import COORDINATOR_RUN, decision_prefix
from teatree.core.modelkit.answer_text import ORDER_KEY, option_label
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task import Task
from teatree.core.models.task_handoff import schedule_card_discussion
from teatree.utils.command_redaction import carries_secret, scrub

MARKER = f"{decision_prefix(COORDINATOR_RUN)}held:"
OPTIONS = (
    CardOption("Run it once", "The coordinator may retry this exact operation once.", recommended=True),
    CardOption("Do not run it", "The coordinator does not run this operation."),
)
_CONTEXT = "held_call"
_USED = "held_call_released_at"
_MARKER_DIGEST_LENGTH = 32


@dataclass(frozen=True, slots=True)
class HeldCall:
    digest: str
    preview: str

    @classmethod
    def of(cls, tool: str, arguments: object, cwd: str) -> "HeldCall | None":
        if not isinstance(arguments, Mapping):
            return None
        directory = Path(cwd or ".").resolve()
        given = {key: value for key, value in arguments.items() if tool != "Bash" or key != "description"}
        packed = json.dumps([tool, given, str(directory)], sort_keys=True, ensure_ascii=False)
        shown = given["command"] if tool == "Bash" and set(given) == {"command"} else json.dumps(given)
        name = "Shell command" if tool == "Bash" else tool.rsplit("__", 1)[-1]
        preview = f"{name} in {directory}: {shown}"
        if len(preview) > MAX_EXHIBIT_CHARS or carries_secret(packed) or scrub(packed) != packed:
            return None
        return cls(hashlib.sha256(packed.encode()).hexdigest(), preview)

    def marker(self, task_pk: int) -> str:
        return f"{MARKER}{task_pk}:{self.digest[:_MARKER_DIGEST_LENGTH]}"

    def context(self, task: Task) -> Mapping[str, object]:
        return {_CONTEXT: {"task": task.pk, "digest": self.digest}, "overlay": task.ticket.overlay}

    def release_for(self, task_pk: int) -> bool:
        with transaction.atomic():
            row = (
                DeferredQuestion.objects.select_for_update()
                .filter(
                    dedupe_marker__startswith=MARKER,
                    evidence__private_context__held_call__digest=self.digest,
                    applied_at__isnull=False,
                    **{f"evidence__{ORDER_KEY}": task_pk},
                )
                .exclude(evidence__has_key=_USED)
                .first()
            )
            if row is None or not _approved(row):
                return False
            row.evidence[_USED] = timezone.now().isoformat()
            row.save(update_fields=["evidence"])
            return True

    def already_decided_for(self, task: Task) -> bool:
        return DeferredQuestion.objects.filter(
            dedupe_marker__in=(self.marker(task.pk), self.marker(task.parent_task_id or 0)),
            answered_at__isnull=False,
        ).exists()


def _approved(row: DeferredQuestion) -> bool:
    return bool(acting_admin_for(row)) and option_label(row.answer_text).casefold() == OPTIONS[0].label.casefold()


def _resume_original(row: DeferredQuestion) -> Task | None:
    context = row.evidence.get("private_context", {}).get(_CONTEXT, {})
    source = Task.objects.filter(pk=context.get("task")).first()
    preview = row.evidence.get("exhibit") or row.evidence.get("quoted", "")
    digest = context.get("digest")
    if source is None or not preview or not isinstance(digest, str):
        return None
    if row.dedupe_marker != HeldCall(digest, preview).marker(source.pk):
        return None
    with transaction.atomic():
        task = schedule_card_discussion(
            source,
            event_id=f"{MARKER}{row.pk}",
            message=(
                "An admin approved a retry of the exact held tool call below. "
                "Use its original arguments and checkout, then verify the result."
                f"\n{fenced('HELD CALL', preview)}\n{data_rule('HELD CALL')}"
            ),
        )
        task.merge_slack_origin(**source.slack_answer_context())
        return task


def apply_held_call_answer(row: DeferredQuestion) -> bool:
    if not acting_admin_for(row):
        return False
    return not _approved(row) or bool(settle_as_order(row, _resume_original))
