"""Two reviews as their reviewers returned them: the severity, kind, basis and answers are theirs, the summaries cut."""

SHOWN_IN_PROSE: dict[str, object] = {
    "severity": "high",
    "kind": "blocking",
    "basis": "executed",
    "summary": "The phase-testing row records worked with 0 missing, by a rule neither the issue nor the plan allows.",
    "file": "docs/smoke/SMOKE_RUBRIC.md",
    "line": 27,
    "subject": "code",
    "necessity": "required",
    "scope": "in_change",
    "citation": "src/teatree/agents/sdk_tool_map.py:47-51",
    "reproduction": "uv run python caps.py -> held ['web_fetch', 'web_search'], missing 6 by literal name",
}
OPTIONAL_WORDING: dict[str, object] = {
    "severity": "low",
    "kind": "nit",
    "basis": "executed",
    "summary": "The code-review row says 'the reviewing phase has not run'; it is overwritten after the merge.",
    "file": "docs/smoke/SMOKE_RUBRIC.md",
    "line": 11,
    "subject": "code",
    "necessity": "optional",
    "scope": "in_change",
    "reproduction": "task list of the ticket -> two reviewing tasks completed",
}
A_VENUE_NOTE: dict[str, object] = {
    "severity": "info",
    "kind": "note",
    "basis": "venue_limit",
    "summary": "No CI check-runs could be read: no pull request exists yet.",
}
#: A review of a change that is one Markdown file: one reproduced blocker, one optional wording point, one note.
HOLD_ON_A_PROSE_CHANGE = [SHOWN_IN_PROSE, OPTIONAL_WORDING, A_VENUE_NOTE]

SHOWN_IN_CODE: dict[str, object] = {
    "severity": "high",
    "kind": "blocking",
    "basis": "executed",
    "summary": "An unknown free-space reading still opens the Database part.",
    "file": "src/teatree/dash/health_bands.py",
    "line": 201,
    "subject": "code",
    "necessity": "required",
    "scope": "in_change",
    "reproduction": "pytest tests/teatree_dash/views/test_health.py -> the part has the open attribute",
}


def read_only_blocker(summary: str, file: str, line: int) -> dict[str, object]:
    return {
        "severity": "medium",
        "kind": "blocking",
        "basis": "documentation",
        "summary": summary,
        "file": file,
        "line": line,
        "subject": "code",
        "necessity": "required",
        "scope": "in_change",
    }


READ_ONLY_BLOCKERS = [
    read_only_blocker(
        "Rubric #3 is unmet: the template renders other sentences than the row asks for.",
        "src/teatree/dash/templates/dash/sections/health_bands.html",
        65,
    ),
    read_only_blocker(
        "Rubric #4 is unmet: both files it says must keep every line are modified.",
        "tests/conformance/test_control_database_health_has_one_reader.py",
        8,
    ),
    read_only_blocker(
        "Rubric #7 is unmet: the page still says an unreadable sample is treated as a failure.", "docs/deploy.md", 46
    ),
    read_only_blocker(
        "Rubric #2 is only partly proven: no test asserts the is-danger class.",
        "tests/teatree_dash/views/test_health.py",
        78,
    ),
]
#: A review with five blockers: one was run, four were read.
HOLD_WITH_ONE_SHOWN_AND_FOUR_READ = [SHOWN_IN_CODE, *READ_ONLY_BLOCKERS, A_VENUE_NOTE]
