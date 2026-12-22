"""Pre-push hook: block when an unambiguous trigger lacks a matching doc diff.

— README and BLUEPRINT drift silently
when source-code changes that introduce new user-visible surface (a top-level
``t3`` command, a new ``Ticket.State`` enum value, a new ``SKILL.md``, a new
``LoopLease`` row name) ship without the matching doc edit.

The hook catches only HIGH-CONFIDENCE triggers — no judgment, no false
positives. Soft cases (renamed flag defaults, user-observable error-message
shape, internal refactors) are governed by the skill prose in
``plugins/t3/skills/ship/SKILL.md`` § Documentation Discipline, where the
agent attests with ``docs: n/a — <reason>``.

On a no-trigger diff the hook is silent. On a trigger paired with the
required doc the hook is silent. Only the unpaired-trigger case prints
a finding and exits non-zero.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from teatree.utils import work_tree

SKILL_CATALOGUE = "docs/skills-and-loops.md"

_REPO_ROOT = Path(__file__).resolve().parents[2]

_CLI_INIT_PATH = "src/teatree/cli/__init__.py"
_TICKET_MODEL_PATH = "src/teatree/core/models/ticket.py"
_SKILL_MD_PATTERN = re.compile(r"^plugins/.+/skills/.+/SKILL\.md$|^skills/.+/SKILL\.md$")

_ADD_TYPER_RE = re.compile(r"""app\.add_typer\(\s*[A-Za-z_][A-Za-z0-9_]*\s*,\s*name\s*=\s*['"][^'"]+['"]""")
_APP_COMMAND_RE = re.compile(r"""app\.command\(\s*\)\s*\(""")
_TEXTCHOICE_ROW_RE = re.compile(r"""^\s*[A-Z][A-Z0-9_]*\s*=\s*['"](?P<value>[a-z0-9_-]+)['"]\s*,""")
_LOOP_LEASE_RE = re.compile(r"""LoopLease\.objects\.(?:acquire|filter|get|get_or_create)\(\s*['"][a-z0-9_-]+['"]""")


@dataclass(frozen=True)
class Finding:
    """Single missing-doc finding produced by the gate."""

    trigger: str
    required_doc: str

    @property
    def message(self) -> str:
        return (
            f"{self.trigger} detected in this push — {self.required_doc} "
            f"must update in the same commit. Add the doc edit and retry, "
            f"or move the trigger to a separate PR."
        )


def _tree() -> work_tree.WorkTree:
    """This project's own work tree, FAIL-LOUD when git cannot name it.

    Every path literal above (``src/teatree/...``, ``README.md``) is relative to
    THIS project's root, so the staged names must be too. Read straight from a
    bare ``git diff`` they are relative to the work-tree top, which is a
    different directory whenever the project is vendored inside a fork — and
    then no trigger prefix ever matches and the gate passes having detected
    nothing. :mod:`teatree.utils.work_tree` is what re-roots them.
    """
    return work_tree.resolve(_REPO_ROOT)


def _staged_diff() -> str:
    return _tree().staged_diff("--diff-filter=ACMR", "-U0")


def _staged_files() -> list[str]:
    return _tree().staged_names("--diff-filter=ACMR")


def _added_files() -> list[str]:
    return _tree().staged_names("--diff-filter=A")


def _added_lines_for_path(diff: str, target_path: str) -> list[str]:
    return _diff_lines_for_path(diff, target_path, sign="+")


def _removed_lines_for_path(diff: str, target_path: str) -> list[str]:
    return _diff_lines_for_path(diff, target_path, sign="-")


def _diff_lines_for_path(diff: str, target_path: str, *, sign: str) -> list[str]:
    header = sign * 3
    lines: list[str] = []
    current_file = ""
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            current_file = raw[4:].removeprefix("b/")
            continue
        if raw.startswith(sign) and not raw.startswith(header) and current_file == target_path:
            lines.append(raw[1:])
    return lines


def _textchoice_values(lines: list[str]) -> set[str]:
    matches = (_TEXTCHOICE_ROW_RE.match(line) for line in lines)
    return {m.group("value") for m in matches if m is not None}


def detect_top_level_command_added(diff: str) -> bool:
    """Detect a new top-level Typer command in ``cli/__init__.py``."""
    added = _added_lines_for_path(diff, _CLI_INIT_PATH)
    return any(_ADD_TYPER_RE.search(line) or _APP_COMMAND_RE.search(line) for line in added)


def detect_ticket_state_added(diff: str) -> bool:
    """Detect a new ``Ticket.State`` enum value in the ticket model.

    Keyed on the stored VALUE, not the row: that is what BLUEPRINT.md documents
    and what the FSM branches on. A value present on both sides of the diff was
    only relabelled, reindented, or moved — the soft cases this module disclaims,
    and the ones that would otherwise demand a doc edit describing no new state.
    """
    added = _textchoice_values(_added_lines_for_path(diff, _TICKET_MODEL_PATH))
    return bool(added - _textchoice_values(_removed_lines_for_path(diff, _TICKET_MODEL_PATH)))


def detect_loop_lease_added(diff: str) -> bool:
    """Detect a new ``LoopLease`` row-name literal in any staged source file."""
    return _scan_added_lines_under(diff, _LOOP_LEASE_RE, ("src/teatree/",))


def detect_new_skill_md(staged_files: list[str], added_files: list[str]) -> bool:
    """Detect a brand-new ``SKILL.md`` file added to the tree."""
    added_set = set(added_files)
    return any(path in added_set and _SKILL_MD_PATTERN.match(path) for path in staged_files)


def _scan_added_lines_under(diff: str, pattern: re.Pattern[str], path_prefixes: tuple[str, ...]) -> bool:
    current_file = ""
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            current_file = raw[4:].removeprefix("b/")
            continue
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        if not any(current_file.startswith(prefix) for prefix in path_prefixes):
            continue
        if pattern.search(raw[1:]):
            return True
    return False


def find_missing_docs(
    diff: str,
    staged_files: list[str],
    added_files: list[str],
) -> list[Finding]:
    """Return one ``Finding`` per trigger without a matching doc diff."""
    files_set = set(staged_files)
    readme_changed = "README.md" in files_set
    catalogue_changed = SKILL_CATALOGUE in files_set
    blueprint_changed = "docs/BLUEPRINT.md" in files_set

    findings: list[Finding] = []

    if detect_top_level_command_added(diff) and not readme_changed:
        findings.append(Finding(trigger="New top-level t3 command", required_doc="README.md"))

    if detect_new_skill_md(staged_files, added_files) and not catalogue_changed:
        findings.append(Finding(trigger="New SKILL.md file", required_doc=SKILL_CATALOGUE))

    if detect_ticket_state_added(diff) and not blueprint_changed:
        findings.append(Finding(trigger="New Ticket.State value", required_doc="docs/BLUEPRINT.md"))

    if detect_loop_lease_added(diff) and not blueprint_changed:
        findings.append(Finding(trigger="New LoopLease row name", required_doc="docs/BLUEPRINT.md"))

    return findings


def _format_failure(findings: list[Finding]) -> str:
    bullets = "\n".join(f"  - {f.message}" for f in findings)
    return (
        "Documentation drift gate:\n\n"
        f"{bullets}\n\n"
        "Either: stage the doc edit in this commit, or move the trigger to\n"
        "a separate PR. Soft cases (renames, internal refactors) belong to\n"
        "the /t3:ship skill's `docs: n/a — <reason>` attestation, not this\n"
        "deterministic gate."
    )


def main() -> int:
    diff = _staged_diff()
    if not diff:
        return 0

    staged = _staged_files()
    added = _added_files()
    findings = find_missing_docs(diff, staged, added)
    if not findings:
        return 0

    print(_format_failure(findings))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
