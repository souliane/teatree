"""The ``worktree repair-container-paths`` command, mixed into ``worktree`` to keep ``worktree.py`` under its cap."""

from typing import Annotated

import typer
from django_typer.management import TyperCommand, command

from teatree.core.worktree.container_path_repair import apply_container_path_repairs, plan_container_path_repairs


class ContainerPathCommands(TyperCommand):
    """Repair surface for rows whose recorded checkout or clone holds other runs."""

    @command(name="repair-container-paths")
    def repair_container_paths(
        self,
        *,
        apply: Annotated[bool, typer.Option("--apply", help="Repoint the rows; without it, only report them.")] = False,
    ) -> None:
        """Repoint rows whose checkout or clone is a directory holding other runs (home, a root); dry run by default."""
        repairs = plan_container_path_repairs()
        if not repairs:
            self.stdout.write("  No registered worktree records a path that holds other runs.")
            return
        moved = apply_container_path_repairs(repairs) if apply else frozenset()
        for repair in repairs:
            self.stdout.write(f"  {repair.render(apply=apply, moved=repair.worktree_pk in moved)}")
