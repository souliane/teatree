from pathlib import Path
from typing import TYPE_CHECKING

from teatree.types import ProvisionStep, RunCommand, RunCommands

if TYPE_CHECKING:
    from teatree.core.models import Worktree
    from teatree.core.worktree.readiness import Probe


def command_argv(command: list[str] | RunCommand | None) -> list[str]:
    args = command.args if isinstance(command, RunCommand) else command
    return args if args and args[0].strip() else []


def command_cwd(command: list[str] | RunCommand | None) -> Path | None:
    return command.cwd if isinstance(command, RunCommand) else None


def command_env(command: list[str] | RunCommand | None) -> dict[str, str]:
    return command.env if isinstance(command, RunCommand) else {}


class RuntimeHooks:
    """Run-time hooks (running services, tests, probes) every overlay answers."""

    @staticmethod
    def run_commands(worktree: "Worktree") -> RunCommands:
        _ = worktree
        return {}

    @staticmethod
    def pre_run_steps(worktree: "Worktree", service: str) -> list[ProvisionStep]:
        _ = (worktree, service)
        return []

    @staticmethod
    def visual_qa_server(worktree: "Worktree") -> RunCommand | None:
        _ = worktree
        return None

    @staticmethod
    def test_command(worktree: "Worktree") -> list[str] | RunCommand:
        _ = worktree
        return []

    @staticmethod
    def lint_command(worktree: "Worktree") -> list[str] | RunCommand:
        """Return the argv (or ``RunCommand``) that lints this worktree."""
        _ = worktree
        return []

    @staticmethod
    def verify_endpoints(worktree: "Worktree") -> dict[str, str]:
        _ = worktree
        return {}

    @staticmethod
    def readiness_probes(worktree: "Worktree") -> list["Probe"]:
        _ = worktree
        return []
