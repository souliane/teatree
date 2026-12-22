"""``t3 <overlay> escapes`` — every recorded gate escape per day, by gate and by session."""

from typing import IO, Annotated, cast

import typer

from teatree.core.factory.escape_series import EscapeDay, daily_series
from teatree.core.machine_output import MachineOutputCommand, emit


def _day_lines(day: EscapeDay) -> list[str]:
    return [
        day.line(),
        *(
            f"  {escape.gate} in {escape.session_id}{'' if escape.disposed else ' [no filed disposition]'}: "
            f"{escape.reason}"
            for escape in day.escapes
        ),
    ]


class Command(MachineOutputCommand):
    help = "Each day's gate escapes, the ones without a filed disposition, per gate and per session."

    def handle(
        self,
        *,
        days: Annotated[int, typer.Option("--days", min=1, help="How many days back, today included.")] = 7,
        json_output: Annotated[bool, typer.Option("--json", help="Print the series as JSON.")] = False,
    ) -> None:
        series = daily_series(days)
        emit(
            [day.as_dict() for day in series],
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human="\n".join(line for day in series for line in _day_lines(day)),
        )
