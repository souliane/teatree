"""What the retry of a run whose context window filled carries in place of the ticket context."""

from dataclasses import dataclass

from teatree.core.modelkit.task_failure_taxonomy import FailureKind, classify_failure
from teatree.core.models import Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.overlay_loader import get_all_overlays
from teatree.utils import git
from teatree.utils.run import CommandFailedError

_MAX_PLAN_CHARS = 3000
_MAX_NOTE_CHARS = 1500
_MAX_FILES = 40


def _bounded(text: str, limit: int, *, keep_tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return f"[truncated]…{text[-limit:]}" if keep_tail else f"{text[:limit]}…[truncated]"


def _fenced(source: str, text: str) -> str:
    fences = (overlay.untrusted_text for overlay in get_all_overlays().values())
    fencer = next(filter(None, fences), None)
    return text if fencer is None else fencer.fence(source, text)


@dataclass(frozen=True, slots=True)
class ExhaustionCarryover:
    tokens: int | None
    plan: str
    files_touched: tuple[str, ...] | None
    progress_note: str

    def lines(self, ticket: Ticket) -> list[str]:
        size = f" ({self.tokens} tokens)" if self.tokens else ""
        lines = [
            "",
            f"The previous run on this task ended with its context window full{size}.",
            "This run starts a new conversation from a compacted brief: the plan, the files touched and the last",
            "progress note below stand in for its earlier tool output.",
        ]
        if self.plan:
            lines.extend(("", "Plan:", _fenced("previous run plan", self.plan)))
        lines.extend(self._files_lines())
        lines.extend(
            ("", "Last progress note:", _fenced("previous run progress note", self.progress_note))
            if self.progress_note
            else ("", "No progress note.")
        )
        if ticket.context.strip():
            lines.extend(("", f"Ticket context omitted; full text: `t3 <overlay> ticket context show {ticket.pk}`"))
        return lines

    def _files_lines(self) -> list[str]:
        if self.files_touched is None:
            return ["", "Files touched: unknown (the worktree or the run's start head could not be read)."]
        if not self.files_touched:
            return ["", "Files touched since the run started: none."]
        shown = self.files_touched[:_MAX_FILES]
        more = len(self.files_touched) - len(shown)
        return [
            "",
            "Files touched since the run started:",
            *(f"  - {path}" for path in shown),
            *([f"  … and {more} more"] if more else []),
        ]


def exhaustion_carryover(task: Task) -> ExhaustionCarryover | None:
    """The carry-over for *task*'s retry, or ``None`` unless its last real attempt filled the context window."""
    last = task.attempts.effective().excluding_parks().order_by("-pk").first()
    if last is None or classify_failure(last.error) != FailureKind.CONTEXT_EXHAUSTED:
        return None
    plan = PlanArtifact.objects.filter(ticket=task.ticket).order_by("-recorded_at", "-pk").first()
    summary = last.result.get("summary") if isinstance(last.result, dict) else None
    return ExhaustionCarryover(
        tokens=last.context_tokens,
        plan=_bounded(plan.plan_text, _MAX_PLAN_CHARS) if plan is not None else "",
        files_touched=_files_touched(task),
        progress_note=_bounded(str(summary or ""), _MAX_NOTE_CHARS, keep_tail=True),
    )


def _files_touched(task: Task) -> tuple[str, ...] | None:
    extra = task.ticket.extra if isinstance(task.ticket.extra, dict) else {}
    heads = extra.get("brief_start_heads")
    start = heads.get(str(task.pk)) if isinstance(heads, dict) else None
    worktree = task_checkout_path(task)
    if not start or not worktree:
        return None
    try:
        changed = git.run_strict(repo=worktree, args=["diff", "--name-only", start]).splitlines()
        untracked = git.run_strict(repo=worktree, args=["ls-files", "--others", "--exclude-standard"]).splitlines()
    except (CommandFailedError, OSError):
        return None
    return tuple(dict.fromkeys([*changed, *untracked]))
