"""Plain-text rendering of a diff run, for a terminal or a paste into a thread.

Marks every changed run with ``[-...-]`` / ``{+...+}`` rather than relying on
colour, so the output survives a log file, a Slack paste and a monochrome
terminal identically.
"""

from teatree.notion_snapshot.diff import ChangedBlock, Segment, line_diff, word_segments
from teatree.notion_snapshot.report import DiffRun, PageDiff
from teatree.notion_snapshot.report_fields import requested_bounds

_MARK = {"added": "+", "removed": "-", "changed": "~"}


def render_text(run: DiffRun) -> str:
    lines = [
        f"{run.title}",
        f"changed {run.changed}  added {run.added}  removed {run.removed}",
        "",
        *_window_lines(run),
        "",
        *_coverage_lines(run),
    ]
    multi_page = len(run.pages) > 1
    for page in run.pages:
        lines.extend(_page_lines(page, multi_page=multi_page))
    return "\n".join(lines).rstrip() + "\n"


def _window_lines(run: DiffRun) -> list[str]:
    lines = [
        *(f"{label.lower():16}: {value}" for label, value in requested_bounds(run.window)),
        f"baseline capture: {run.effective_since.isoformat()}",
        f"newest capture  : {run.pages[0].after.captured_at.isoformat()}",
    ]
    if run.nearest_used:
        lines.append(
            "NOTE  --nearest was used: no capture predates the requested cutoff, so the real "
            f"cutoff of this report is {run.effective_since.isoformat()}, not the requested one."
        )
    return lines


def _coverage_lines(run: DiffRun) -> list[str]:
    lines = ["coverage:"]
    lines.extend(f"  covered     {page.page_id}  {page.title}".rstrip() for page in run.pages)
    for page in run.uncovered:
        lines.extend(
            [
                f"  NOT COVERED {page.page_id}  {page.title}".rstrip(),
                f"              reason: {page.reason}",
            ]
        )
    return [*lines, ""]


def _page_lines(page: PageDiff, *, multi_page: bool) -> list[str]:
    if not page.changes:
        return [f"== {page.title or page.page_id} — no change in this window", ""] if multi_page else []
    lines = [f"== {page.title or page.page_id}", ""] if multi_page else []
    section: str | None = None
    for change in page.changes:
        if change.anchor.section != section:
            section = change.anchor.section
            lines.extend([f"-- {section or '(page intro)'}", ""])
        lines.extend(_change_lines(change))
    return lines


def _change_lines(change: ChangedBlock) -> list[str]:
    crumb = f" under “{change.anchor.heading}”" if change.anchor.heading else ""
    lines = [f"[{_MARK[change.change]} {change.change}] {change.anchor.kind}{crumb}"]
    if change.before is not None and change.after is not None and change.anchor.kind == "code":
        before_lines, after_lines = line_diff(change.before.text, change.after.text)
        lines.extend(f"  - {line.marker}{line.text}" for line in before_lines)
        lines.extend(f"  + {line.marker}{line.text}" for line in after_lines)
        return [*lines, ""]
    if change.before is not None and change.after is not None:
        before_segments, after_segments = word_segments(change.before.text, change.after.text)
        lines.extend([f"  - {_marked(before_segments, '[-', '-]')}", f"  + {_marked(after_segments, '{+', '+}')}"])
        return [*lines, ""]
    if change.before is not None:
        lines.append(f"  - {change.before.text}")
    if change.after is not None:
        lines.append(f"  + {change.after.text}")
    return [*lines, ""]


def _marked(segments: list[Segment], open_mark: str, close_mark: str) -> str:
    return "".join(
        f"{open_mark}{segment.text}{close_mark}" if segment.changed else segment.text for segment in segments
    )
