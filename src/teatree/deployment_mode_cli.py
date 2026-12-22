"""The entrypoint's deployment-mode check."""

import sys
from typing import TYPE_CHECKING

from teatree.deploy_roles import EX_BAD_CALL, EX_USAGE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


def main(read_lines: "Callable[[], Iterable[str]]") -> int:
    if sys.argv[1:] != ["check"]:
        sys.stderr.write("usage: python -m teatree.deployment_mode check\n")
        return EX_BAD_CALL
    try:
        lines = read_lines()
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return EX_USAGE
    sys.stdout.writelines(f"deployment-mode: {line}\n" for line in lines)
    return 0
