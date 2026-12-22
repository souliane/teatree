"""``t3 teatree notion`` — capture Notion pages over time and diff the captures.

The Notion API exposes no page version history: there is no revision to fetch, so
"what changed since Tuesday?" is answerable only against captures taken before
Tuesday. ``snapshot`` takes them; ``diff`` reads them.

The report goes to stdout — redirect it (``> changes.html``) rather than naming a
destination flag. ``diff`` reads only the local capture history, so it needs no
credential at all; ``snapshot`` talks to Notion with the integration token.

Exit codes, because an unattended caller must be able to branch:

* ``0`` — done
* ``1`` — bad arguments (unreadable ``--since``, unknown ``--format``)
* ``3``, ``4``, ``6``, ``14``, … — the Notion condition's own code, from
  :mod:`teatree.backends.notion.errors` (no token, bad token, the token cannot see the
  page, page archived)
* ``20`` — ``diff``: no capture predates the requested cutoff, so the window has no baseline
* ``21`` — ``diff``: nothing has ever been captured for this page
* ``22`` — ``diff``: the two ends of the window came from different renderers
"""

import json as json_lib
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.backends.notion.credentials import build_notion_client
from teatree.backends.notion.errors import NotionError, normalize_object_id
from teatree.notion_snapshot import seed_import
from teatree.notion_snapshot.capture import CaptureRun, PageCapture, capture_tree
from teatree.notion_snapshot.html_report import render_html
from teatree.notion_snapshot.report import build_diff_run
from teatree.notion_snapshot.store import SnapshotStoreError, default_store
from teatree.notion_snapshot.text_report import render_text
from teatree.notion_snapshot.timespec import TimeSpecError, resolve_window

_FORMATS = ("html", "text", "json")
_PAGE_HELP = "Page id or notion.so URL."


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Group root — forces sub-commands to be addressed by name."""

    @command(name="snapshot")
    def snapshot(
        self,
        page: Annotated[str, typer.Argument(help=_PAGE_HELP)],
        *,
        recurse: Annotated[bool, typer.Option("--recurse", help="Also capture every sub-page.")] = False,
        overlay: Annotated[str, typer.Option("--overlay", help="Overlay whose token routing to use.")] = "",
        json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
    ) -> None:
        """Capture the page now and add it to the history.

        Capturing an unchanged page is cheap and records that the page was looked
        at again — it writes no second copy of the body and invents no change
        point, so the next diff still measures from the real edit.
        """
        page_id = self._page_id(page)
        try:
            client = build_notion_client(overlay or None)
            run = capture_tree(
                PageCapture(client), default_store(), page_id, recurse=recurse, captured_at=datetime.now(UTC)
            )
        except NotionError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(exc.exit_code) from exc
        self._emit_capture(run, json_output=json_output)
        raise SystemExit(0)

    @command(name="diff")
    def diff(
        self,
        page: Annotated[str, typer.Argument(help=_PAGE_HELP)],
        *,
        since: Annotated[str, typer.Option("--since", help="ISO stamp, an age (2d), or a weekday.")] = "",
        until: Annotated[str, typer.Option("--until", help="End of the window. Defaults to the newest capture.")] = "",
        nearest: Annotated[
            bool,
            typer.Option("--nearest", help="Fall back to the oldest capture when none predates --since."),
        ] = False,
        output_format: Annotated[str, typer.Option("--format", help="html | text | json.")] = "html",
    ) -> None:
        """Diff the page between the capture at ``--since`` and the newest one.

        Ages count elapsed time. Local dates use the offset in effect on that date.
        Give an explicit UTC offset for skipped or repeated local times.

        Refuses when no capture predates ``--since``: the oldest capture held is
        not the requested date, and captioning it as such would answer a question
        the history cannot answer. Sub-pages are covered exactly as far as they
        were captured, and the report names the ones it could not reach.
        """
        if output_format not in _FORMATS:
            self.stderr.write(f"unknown --format {output_format!r}; expected one of {', '.join(_FORMATS)}.")
            raise SystemExit(1)
        try:
            window = resolve_window(since, until, nearest=nearest)
        except TimeSpecError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(1) from exc
        try:
            run = build_diff_run(default_store(), self._page_id(page), window)
        except SnapshotStoreError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(exc.exit_code) from exc
        renderers = {
            "html": lambda: render_html(run, generated_at=datetime.now().astimezone()),
            "text": lambda: render_text(run),
            "json": lambda: json_lib.dumps(run.as_dict(), indent=2),
        }
        self.stdout.write(renderers[output_format]())
        raise SystemExit(0)

    @command(name="import-captures")
    def import_captures(
        self,
        page: Annotated[str, typer.Argument(help=_PAGE_HELP)],
        *,
        source_dir: Annotated[
            str,
            typer.Option("--source-dir", help="Session tree holding the connector's tool-result files."),
        ] = "",
        json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
    ) -> None:
        """Seed the history from page fetches an interactive session already left on disk.

        These predate the store, so importing them is the difference between a
        history that starts today and one that reaches back weeks. They are
        recorded under their own source and are never diffed against a capture
        this command took.
        """
        summary = seed_import.import_tool_results(
            default_store(),
            page_id=self._page_id(page),
            search_root=Path(source_dir) if source_dir else seed_import.DEFAULT_SEARCH_ROOT,
        )
        if json_output:
            self.stdout.write(json_lib.dumps(summary.as_dict()))
        else:
            self.stdout.write(
                f"scanned {summary.scanned} file(s), {summary.matched} of this page, "
                f"recorded {summary.recorded} new observation(s), wrote {summary.bodies_written} body/bodies."
            )
        raise SystemExit(0)

    def _page_id(self, reference: str) -> str:
        try:
            return normalize_object_id(reference)
        except NotionError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(exc.exit_code) from exc

    def _emit_capture(self, run: CaptureRun, *, json_output: bool) -> None:
        if json_output:
            self.stdout.write(json_lib.dumps(run.as_dict()))
            return
        fresh = sum(1 for outcome in run.recorded if outcome.body_was_new)
        self.stdout.write(
            f"captured {len(run.recorded)} page(s): {fresh} changed or new, "
            f"{len(run.recorded) - fresh} unchanged since the last capture."
        )
        for outcome in run.recorded:
            state = "changed" if outcome.body_was_new else "unchanged"
            self.stdout.write(f"  {state:<9} {outcome.page_id}  {outcome.observation.title}".rstrip())
        for skipped in run.skipped:
            self.stdout.write(f"  SKIPPED   {skipped.page_id}  {skipped.title} — {skipped.reason}")
