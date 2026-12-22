"""A card's exhibit: the exact text it asks about, replied once in the card's own thread as section blocks."""

from collections.abc import Iterator
from typing import TYPE_CHECKING

from teatree.core.modelkit.card_composition import postable
from teatree.core.modelkit.question_card import SLACK_SECTION_CHARS, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm.admin_post_contract import text_problems
from teatree.core.owner_dm.card_topics import card_thread
from teatree.core.publishing.slack_blocks import context, section
from teatree.core.question_heal import live_owner_questions
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

EXHIBIT_LABEL = "The exact text this question asks about:"
EXHIBIT_TEXT = "The exact text this question asks about."


def exhibit_key(row: DeferredQuestion) -> str:
    """The ping-ledger key under which the exhibit reply of *row* is sent, and read back as delivered."""
    return f"question-exhibit:{row.stable_notify_ref}"


def exhibit_blocks(row: DeferredQuestion) -> list[RawAPIDict]:
    """The card's exhibit as section blocks under a label, split at blank lines.

    The label leads so the owner mention the DM adds goes in its own block and never into the exhibit's text.
    """
    card = QuestionCard.from_row(row.evidence, row.options_json)
    exhibit = card.exhibit.strip() if card is not None else ""
    # A diff is not prose: where the rules for an admin's message would refuse it, it goes out quoted.
    mark = ">" if text_problems(exhibit) else ""
    step = SLACK_SECTION_CHARS - len(mark)
    chunks: list[str] = []
    for lines in exhibit.split("\n\n"):
        paragraph = "\n".join(f"{mark}{line}" for line in lines.split("\n"))
        for start in range(0, max(len(paragraph), 1), step):
            piece = paragraph[start : start + step]
            # A cut inside a line leaves the rest of it unquoted, so the piece is quoted again.
            if start and paragraph[start - 1] != "\n":
                piece = f"{mark}{piece}"
            if chunks and not start and len(chunks[-1]) + len(piece) + 2 <= SLACK_SECTION_CHARS:
                chunks[-1] += f"\n\n{piece}"
            else:
                chunks.append(piece)
    return [context(EXHIBIT_LABEL), *map(section, filter(None, chunks))] if any(chunks) else []


def missing_exhibits(*, backend: "MessagingBackend | None", user_id: str) -> Iterator[tuple[str, NotifyOptions]]:
    """The reply under each posted card with its exhibit, keyed so the ping ledger sends it once."""
    for row in live_owner_questions():
        if row.slack_ts and postable(row.composed_at, row.evidence) and (blocks := exhibit_blocks(row)):
            yield (
                exhibit_key(row),
                NotifyOptions(
                    backend=backend,
                    user_id=user_id or None,
                    thread_ts=card_thread(row),
                    question_id=row.pk,
                    linkify=False,
                    blocks=blocks,
                ),
            )
