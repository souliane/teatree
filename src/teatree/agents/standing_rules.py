"""The owner's standing rules in force, read from the factory ledger into every headless brief and coordinating turn.

A rule they state lives in a `Directive` row (their words, the rule, their always answer), never in a harness memory
file. A row binds from that answer until it is rejected or reverted: one still waiting for it is never shown as a rule.
"""

from teatree.agents.data_fence import clean_line, data_rule, fenced
from teatree.agents.decision import Kind
from teatree.agents.judge import observe
from teatree.agents.rule_questions import standing_view
from teatree.core.asking.standing_question import capture_and_ask
from teatree.core.intake.standing_rule_words import asks_for_a_standing_rule
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.models import Directive

MAX_RULE_TOKENS = 8_000
CHARS_PER_TOKEN = 4
MAX_FIELD_CHARS = 2_000
TITLE_CHARS = 100
FAILURE_CHARS = 280

_LABEL = "STANDING RULES"
_TITLES_ONLY_LINE = "These rules are over the size line, so only their titles are listed."


def standing_rule_lines() -> tuple[str, ...]:
    """The rules in force, oldest first: the rule, its date and their words; one stated line when the read fails."""
    outcome = guarded_read("standing rules", _rule_lines, neutral=())
    if outcome.failed:
        failure = f"Standing rules: read failed: {type(outcome.error).__name__}: {outcome.error}"
        return (clean_line(failure, FAILURE_CHARS),)
    return outcome.value


def _rule_lines() -> tuple[str, ...]:
    rows = list(Directive.objects.in_force().order_by("created_at", "pk"))
    if not rows:
        return ("Standing rules: none (read ok)",)
    whole = [_whole(row) for row in rows]
    titles_only = sum(map(len, whole)) > MAX_RULE_TOKENS * CHARS_PER_TOKEN
    listed = [_title(row) for row in rows] if titles_only else whole
    return (
        "Standing rules the owner admitted (read by code from the factory ledger; each binds you until it is retired):",
        fenced(_LABEL, "\n".join(listed)),
        data_rule(_LABEL),
        *((_TITLES_ONLY_LINE,) if titles_only else ()),
    )


def capture_standing_rule(task_pk: int, words: str, *, confirmed: bool = False) -> int | None:
    """Capture an admin's *words* once per task and ask them for always or once; ``None`` when they ask for no rule.

    Only words that start with ``factory:`` or say they should become a standing rule are captured, or plain words they
    *confirmed* are for always; only their always answer admits the row.
    """
    captured = Directive.objects.filter(extra__coordinator_task=task_pk).values_list("pk", flat=True).first()
    if captured is not None:
        return captured
    if not confirmed:
        standing = asks_for_a_standing_rule(words)
        observe(Kind.STANDING_RULE, standing_view(words), standing)
        if not standing:
            return None
    return capture_and_ask(words, source=Directive.Source.INCOMING_EVENT, conversation=task_pk).pk


def _rule(row: Directive) -> str:
    return row.constraint_statement or row.raw_text


def _whole(row: Directive) -> str:
    return (
        f"#{row.pk} {row.created_at.date().isoformat()} | rule: {clean_line(_rule(row), MAX_FIELD_CHARS)}"
        f" | the owner's words: {clean_line(row.raw_text, MAX_FIELD_CHARS)}"
    )


def _title(row: Directive) -> str:
    return f"#{row.pk} {row.created_at.date().isoformat()} | {clean_line(_rule(row), TITLE_CHARS)}"
