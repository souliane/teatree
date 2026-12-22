"""``t3 <overlay> logs search``: one read-only search over saved logs, admission holds and cloud history."""

import re
from datetime import UTC, datetime, timedelta
from typing import IO, Annotated, NoReturn, cast

import typer
from django.utils import timezone
from django_typer.management import command, initialize

from teatree.core.factory.log_search import MAX_LIMIT, LogQuery, LogSearch, search_logs
from teatree.core.machine_output import MachineOutputCommand, emit
from teatree.utils.stdin_text import text_or_stdin

_RELATIVE = re.compile(r"(\d+)([mhd])")
_UNITS = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1)}
_UNAVAILABLE_EXIT = 3
_REFUSED_EXIT = 2


class Command(MachineOutputCommand):
    help: str = "Search the factory's saved logs, admission holds and cloud log history (read-only)"

    @initialize()
    def init(self) -> None:
        """``t3 <overlay> logs`` group root."""

    @command()
    def search(
        self,
        *,
        text: Annotated[str, typer.Option("--text", help="Text a hit must contain, any case; empty matches all.")] = "",
        since: Annotated[
            str, typer.Option("--since", help="Window start: ISO 8601 (UTC if unzoned) or 30m/2h/3d ago.")
        ] = "1h",
        until: Annotated[str, typer.Option("--until", help="Window end, same forms; empty means now.")] = "",
        limit: Annotated[int, typer.Option("--limit", help=f"Most hits, newest first (1-{MAX_LIMIT}).")] = 100,
        json_output: Annotated[bool, typer.Option("--json", help="Emit JSON on stdout.")] = False,
    ) -> None:
        """Hits name their source and UTC time; secrets and personal data are removed; exit 3 if a source is down."""
        text = text_or_stdin(text)
        now = timezone.now()
        try:
            query = LogQuery(text, _instant(since, now), _instant(until, now) if until else now, limit)
        except (ValueError, OverflowError) as refusal:
            self._refuse(str(refusal))
        if not 1 <= limit <= MAX_LIMIT:
            self._refuse(f"--limit must be between 1 and {MAX_LIMIT}")
        if query.since > query.until:
            self._refuse("--since is after --until")
        result = search_logs(query)
        self.print_result = False
        emit(
            result.as_json(),
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=_lines(result),
        )
        if result.unavailable:
            raise SystemExit(_UNAVAILABLE_EXIT)

    def _refuse(self, reason: str) -> NoReturn:
        self.stderr.write(f"logs search: {reason}\n")
        raise SystemExit(_REFUSED_EXIT)


def _instant(value: str, now: datetime) -> datetime:
    if (relative := _RELATIVE.fullmatch(value)) is not None:
        return now - int(relative[1]) * _UNITS[relative[2]]
    at = datetime.fromisoformat(value)
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def _lines(result: LogSearch) -> str:
    hits = [
        f"{hit.at.astimezone(UTC).isoformat(timespec='milliseconds')} {hit.source} {hit.where} {hit.text}\n"
        for hit in result.hits
    ]
    sources = [
        f"{source.source}: {source.status} ({len(source.hits)} hits){f' - {source.detail}' if source.detail else ''}\n"
        for source in result.sources
    ]
    return "".join([*hits, *sources])
