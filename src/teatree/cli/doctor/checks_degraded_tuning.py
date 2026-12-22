"""``_check_*`` probe for tuning values the factory is running on their shipped default (`t3 doctor check`).

A tuning value whose store could not be read is served from its shipped default so the run that read it does
not fail; this probe is the other half, so the fallback is never silent.
"""

import typer

from teatree.agents.degraded_tuning import degraded_tuning_values


def _check_no_tuning_value_degraded() -> bool:
    degraded = degraded_tuning_values()
    if not degraded:
        typer.secho("OK    Tuning values: every one reads from its store", fg=typer.colors.GREEN)
        return True
    for key, detail in sorted(degraded.items()):
        typer.secho(
            f"FAIL  Tuning value {key}: running on its shipped default since {detail.get('since', '?')} "
            f"({detail.get('reason', 'unreadable')}). Check the control DB for a lock, an empty file or corruption; "
            "the next successful read clears this.",
            fg=typer.colors.RED,
        )
    return False
