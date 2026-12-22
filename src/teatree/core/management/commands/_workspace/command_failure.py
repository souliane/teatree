"""How a workspace command fails: its message on stderr, then exit 1."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable


def die(write_err: "Callable[[str], object]", message: str) -> None:
    """Write ``message`` to stderr then exit 1."""
    write_err(message)
    raise SystemExit(1)


def raise_on_cleanup_failures(
    results: list[str],
    write_out: "Callable[[str], object]",
    write_err: "Callable[[str], object]",
) -> None:
    """Exit 1 if any genuinely-failed push/abandon line is in ``results``.

    A failed push/abandon must stop the caller (e.g. the followup loop). A ``Skipped:``
    line is a benign no-op, not a failure.
    """
    failed = [r for r in results if r.startswith(("Push failed:", "Abandon failed:"))]
    if failed:
        for line in results:
            write_out(line)
        write_err(f"clean-all: {len(failed)} push/abandon failure(s).")
        raise SystemExit(1)
