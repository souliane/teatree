"""What a gating check answers when it could not read what it judges."""

import typer


def crashed_check(subject: str, exc: Exception) -> bool:
    """Name the crash as a FAIL and return ``False``: the run goes on, and an unread answer is never a pass."""
    typer.echo(f"FAIL  {subject} could not be checked: {exc.__class__.__name__}: {exc}")
    return False
