"""Whether a quality tool asked for here runs here, or as a typed job in a run pod, and what that run came to.

A control-plane role (``in_control_plane``) never starts what a checkout names: the tool's command hands the
checkout's commit to a run pod through the overlay's sandbox, and exits with what the job came to. In a run pod or
a clone the tool runs here.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

import typer

from teatree.core import overlay_loader
from teatree.core.overlays import sandbox as sandbox_seam
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.deploy_roles import in_control_plane
from teatree.types import DECLARED_DATABASE_KIND
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.git_branch import head_sha
from teatree.utils.git_containment.checkout_content import QualityTool
from teatree.utils.run import CommandFailedError

#: The base a job names for a tool whose words carry none; validated like any other.
NO_BASE: Final = "HEAD"
REFUSED_STATUS: Final = 1
WRONG_TREE_STATUS: Final = 2


@dataclass(frozen=True, slots=True)
class RoutedRun:
    """How the tool's run in a run pod, or its refusal before one, ended: the exit status and what to tell."""

    status: int
    report: str

    def exit(self) -> NoReturn:
        typer.echo(self.report, err=self.status != 0)
        raise typer.Exit(code=self.status)


class QualityJobRoute:
    @staticmethod
    def run(
        tool: QualityTool,
        repo: Path,
        *,
        base: str = NO_BASE,
        expect_sha: str = "",
        not_carried: Sequence[str] = (),
    ) -> RoutedRun | None:
        """``None`` where *tool* runs here; else its run in a run pod, or why none was started.

        *not_carried* names the options given that a job does not take: the job runs only the tool's fixed words.
        """
        if not in_control_plane():
            return None
        what = f"the {tool} checks"
        head = QualityJobRoute._head(what, repo, expect_sha=expect_sha, not_carried=not_carried)
        if isinstance(head, RoutedRun):
            return head
        ensure_django()
        if refused := QualityJobRoute.services_refusal(what, repo):
            return RoutedRun(REFUSED_STATUS, refused)
        if (seam := sandbox_seam.sandbox()) is None:
            return RoutedRun(REFUSED_STATUS, f"{what}: no installed overlay runs run pods for this role")
        status, report = seam.quality_job(tool.value, repo, head=head, base=base)
        return RoutedRun(status, report)

    @staticmethod
    def _head(what: str, repo: Path, *, expect_sha: str, not_carried: Sequence[str]) -> str | RoutedRun:
        """The commit a job judges, or why no job is started for it."""
        if not_carried:
            given = ", ".join(not_carried)
            return RoutedRun(WRONG_TREE_STATUS, f"{what} run in a run pod here, which takes no {given}: drop them")
        try:
            head = head_sha(str(repo))
        except (OSError, CommandFailedError) as exc:
            return RoutedRun(REFUSED_STATUS, f"{what}: {repo} has no commit to judge ({exc})")
        if expect_sha and not head.startswith(expect_sha.strip()):
            return RoutedRun(WRONG_TREE_STATUS, f"{what}: {repo} is at {head}, not {expect_sha}; nothing was judged")
        return head

    @staticmethod
    def services_refusal(what: str, repo: Path) -> str:
        """Why *repo*'s project cannot be checked in a run pod (its database or services), or ``""``."""
        if (worktree := match_worktree_by_path(str(repo))) is None:
            return ""
        overlay = overlay_loader.get_overlay_for_worktree(worktree)
        strategy = overlay.db_import_strategy(worktree)
        declared = [
            name
            for name, present in (
                # A repository's declared database is its tenants' data; its quality jobs never read it.
                ("a database import", strategy is not None and strategy.get("kind") != DECLARED_DATABASE_KIND),
                ("services", bool(overlay.services_config(worktree))),
                ("a compose file", bool(overlay.compose_file(worktree))),
                ("containers", bool(overlay.docker_services(worktree))),
            )
            if present
        ]
        if not declared:
            return ""
        return (
            f"{what} of {repo} need {' and '.join(declared)} its project declares, and a quality job gets no project "
            "database or services in a run pod: nothing was run"
        )
