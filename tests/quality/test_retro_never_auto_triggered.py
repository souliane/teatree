# test-path: cross-cutting — reads every skill, hook and agent text an agent is handed
"""No skill, hook or agent text tells an agent to run retro on its own.

Retro runs only when the owner or the coordinator asks for it. Every sentence that
told an agent to run it at the end of a session, before compaction or after a failure
was a trigger nothing could enforce, and each one is deleted. This pin reads the
shipped text of every surface an agent is handed and fails on a clause that mentions
retro as an action together with an invocation verb or an automatic cue, unless the
clause negates it or says it waits for a request.

Clauses that only name retro (``retro finding``, ``RETRO_RECORDED``, "the retrospective")
are not invocations and stay legal.
"""

import re
from pathlib import Path

import pytest

from teatree.quality.local_verification import instruction_pages

_ROOT = Path(__file__).parents[2]
_MIN_FILES_READ = 100

_RETRO_ACTION = re.compile(r"/t3:retro|\bt3:retro\b|(?<![\w/.-])retro(?![\w-])(?!\s+finding)", re.IGNORECASE)
_INVOCATION_VERB = re.compile(r"\b(?:run|runs|load|invoke|execute|suggest|trigger|self-trigger)\b", re.IGNORECASE)
_AUTOMATIC_CUE = re.compile(
    r"\bend of\b[^.;|]{0,40}?\bsession\b|\bbefore (?:ending|compaction|your final response)\b|\bafter a failure\b"
    r"|\bwrap(?:ping)? up\b|\bwhen done\b|\bproactively\b|\b\d+\+? tool calls\b|\bretro \+",
    re.IGNORECASE,
)
_ESCAPE = re.compile(
    r"\b(?:never|no longer|(?:do|does|must|should|may)\s+\W*not|without ever|only when|on request|when asked)\b",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"(?<=[.;!?])\s+|\|")


def _scanned_files() -> list[Path]:
    globs = (
        "skills/**/*.md",
        "agents/*.md",
        "hooks/**/*.py",
        "hooks/**/*.json",
        "hooks/**/*.sh",
        "src/teatree/agents/**/*.py",
    )
    files = {*instruction_pages(_ROOT), *(path for pattern in globs for path in _ROOT.glob(pattern))}
    return sorted(path for path in files if path.is_file())


def _auto_triggers_retro(text: str) -> bool:
    return any(
        _RETRO_ACTION.search(clause)
        and (_INVOCATION_VERB.search(clause) or _AUTOMATIC_CUE.search(clause))
        and not _ESCAPE.search(clause)
        for line in text.splitlines()
        for clause in _CLAUSE.split(line)
    )


def test_no_shipped_text_tells_an_agent_to_run_retro_on_its_own() -> None:
    files = _scanned_files()
    assert len(files) >= _MIN_FILES_READ, f"the scan read {len(files)} files; a glob stopped matching"

    offenders = [
        f"{path.relative_to(_ROOT)}:{number}: {line.strip()[:120]}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
        if _auto_triggers_retro(line)
    ]
    assert not offenders, f"text that triggers retro without being asked: {offenders}"


@pytest.mark.parametrize(
    "line",
    [
        "Load `/t3:retro` and execute it. This captures lessons while the full session context is still available.",
        ("Before ending any session that involved multi-file edits, run `/t3:next` (which includes `/t3:retro`)."),
        "- **After 15+ tool calls**, suggest `/t3:next` or `/t3:retro` to preserve findings before compaction.",
        "- `skills-and-sessions.md`: Skill File Writes Require a Git Repo; Run Retro Before Ending Sessions;",
        '    "When done, run /t3:next to wrap up (retro + the result envelope + a summary).",',
        '        "1. Run `/t3:retro` to capture lessons from this session and commit any skill fixes.",',
        'description: Use when user says "retro", "retrospective", or at the end of a non-trivial work session.',
        "At the end of every session, run /t3:retro without waiting to be asked.",
        "At the end of every session, run /t3:retro, not later.",
    ],
)
def test_the_pin_catches_each_trigger_the_tree_carried(line: str) -> None:
    assert _auto_triggers_retro(line)


@pytest.mark.parametrize(
    "line",
    [
        "As a sub-agent implementing a ticket, do **not** run `/t3:retro` as a per-ticket synthesis step.",
        "A headless sub-agent runs and auto-compacts without ever running `/t3:retro`.",
        "Run the RETRO_RECORDED transition and the retrospective cost recorder.",
    ],
)
def test_the_pin_leaves_a_negation_and_a_bare_mention_alone(line: str) -> None:
    assert not _auto_triggers_retro(line)
