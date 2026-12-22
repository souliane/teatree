"""Recipe score and explicit snapshot recording with deduped approval questions."""

from typing import IO, Annotated, cast

import typer
from django_typer.management import command, initialize

from teatree.core.factory.factory_score import FactoryScore, FactoryScoreDict, score
from teatree.core.factory.recipe_approval import APPROVE, RECIPE_APPROVAL_PREFIX, approval_key
from teatree.core.machine_output import MachineOutputCommand, emit
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.factory_score_snapshot import FactoryScoreSnapshot
from teatree.utils.git_branch import head_sha
from teatree.utils.overlay_pin import pinned_overlay_name


def _overlay() -> str:
    return pinned_overlay_name()


def _render(result: FactoryScore) -> str:
    agg = "None (untrustworthy)" if result.aggregate is None else f"{result.aggregate:.4f}"
    coverage = f"{result.coverage:.2f}/{result.coverage_floor:.2f}"
    lines = [
        f"factory score: {agg}  verdict={result.verdict}  coverage={coverage}",
        f"recipe {result.recipe_sha[:12]} approved={result.recipe_approved} window={result.window_days}d",
    ]
    for sig in result.signals:
        norm = "—" if sig.normalized is None else f"{sig.normalized:.3f}"
        lines.append(
            f"  {sig.provider_id}: status={sig.status} value={sig.value} norm={norm} weight={sig.weight} red={sig.red}"
        )
    return "\n".join(lines)


_RECIPE_APPROVAL_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("The scoring recipe is not the one you approved.",),
    blocker="Only the owner approves how the factory is scored.",
    why="The scoring recipe changed, and the factory only trusts a recipe you approved.",
    options=(
        CardOption(APPROVE, "I mark this scoring recipe as approved.", recommended=True),
        CardOption("Keep the current recipe", "I leave this scoring recipe unapproved."),
    ),
    about=CardSubject.factory("The recipe the factory is scored with"),
)


def _queue_recipe_approval(recipe_sha: str) -> bool:
    """Queue one approval question per unapproved sha; ``True`` if a new row was written.

    Deduped on the sha-derived ``options_hash`` so a re-scored read against the
    same unapproved recipe never queues a second question.
    """
    dedup_key = approval_key(recipe_sha)
    if DeferredQuestion.objects.filter(options_hash=dedup_key).exists():
        return False
    DeferredQuestion.record(
        "Can the factory use the new scoring recipe?",
        dedupe_marker=f"{RECIPE_APPROVAL_PREFIX}{recipe_sha}",
        options_hash=dedup_key,
        card=_RECIPE_APPROVAL_CARD,
    )
    return True


class Command(MachineOutputCommand):
    """Score the factory against the committed recipe."""

    @initialize()
    def init(self) -> None:
        """``t3 <overlay> recipe`` group root."""

    @command()
    def score(
        self,
        *,
        window_days: Annotated[
            int,
            typer.Option("--window-days", help="Trailing window width in days (default 28)."),
        ] = 28,
        json_output: Annotated[
            bool,
            typer.Option("--json", help="Emit the score payload as JSON instead of the human view."),
        ] = False,
        record: Annotated[
            bool,
            typer.Option("--record", help="Persist a FactoryScoreSnapshot."),
        ] = False,
    ) -> FactoryScoreDict:
        """Compute the recipe-weighted factory score over the trailing window.

        Read-only by default. ``--record`` persists a snapshot and queues one
        approval question per unapproved recipe sha.
        """
        overlay = _overlay()
        result = score(window_days=window_days, overlay=overlay)
        if record:
            FactoryScoreSnapshot.objects.record_snapshot(result, tree_sha=_safe_head_sha(), overlay=overlay)
            if not result.recipe_approved and _queue_recipe_approval(result.recipe_sha):
                self.stderr.write(f"  recipe {result.recipe_sha[:12]} unapproved — queued one approval question.")
        payload = result.to_dict()
        self.print_result = False
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=_render(result),
        )
        return payload


def _safe_head_sha() -> str:
    """The HEAD sha for provenance, or ``""`` when not inside a git tree."""
    try:
        return head_sha()
    except RuntimeError:
        return ""
