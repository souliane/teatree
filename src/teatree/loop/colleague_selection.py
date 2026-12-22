"""Selection-time filter: a colleague-facing scanner runs only when the active preset allows its action."""

from teatree.core.colleague_actions import ALL_ACTIONS
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.loop.job_identity import _ScannerJob

#: What a scanner that declares no ``colleague_action`` is decided as: allowed only by ``*``.
UNDECLARED_ACTION = ALL_ACTIONS


def declared_colleague_action(scanner: object) -> str | None:
    """The action *scanner* declares; ``None`` when it is not colleague-facing."""
    return getattr(type(scanner), "colleague_action", UNDECLARED_ACTION)


def colleague_jobs_selected(jobs: list[_ScannerJob]) -> list[_ScannerJob]:
    return [
        job
        for job in jobs
        if (action := declared_colleague_action(job.scanner)) is None or colleague_action_allowed(action)
    ]
