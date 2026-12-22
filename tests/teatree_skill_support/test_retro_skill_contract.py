"""The retro skill is short, runs on request, and files, writes, edits and commits nothing.

The runtime half of the memory invariant is pinned by
``tests/test_no_agent_memory_dependency.py``: an assistant's ``MEMORY.md``
is a convenience for the assistant, never a functional input to the factory. This
is the OUTPUT half — retro must not produce one either — widened to every other
step the skill used to carry: filing a ticket, editing a skill, committing or pushing.
Its one durable home is ``t3 <overlay> retro finding``.

Teeth, all read from the shipped prose rather than from a summary of it:

*   a size ceiling and no ``references/`` directory;
*   a hard ban on the assistant-memory PATHS — naming one is a discovery recipe;
*   a write-instruction ban — a write verb plus a memory noun in DESTINATION
    position, judged per CLAUSE. A clause that negates escapes, so "retro never
    writes a memory file" stays sayable while an instruction appended to it does not;
*   the same per-clause judgement for a ticket-filing, skill-edit, commit or push step;
*   a positive pin on the two sentences that state when retro runs and what it never does.
"""

import re
from pathlib import Path

import pytest

_RETRO_SKILL_DIR = Path(__file__).parents[2] / "skills" / "retro"
_RETRO_SKILL = _RETRO_SKILL_DIR / "SKILL.md"
_MAX_SKILL_LINES = 60

_RUNS_ONLY_ON_REQUEST = "Retro runs only when the owner or the coordinator asks for it."
_NEVER_DOES = "Retro never files a ticket, never writes a memory file, never edits a skill and never commits."

#: Assistant-memory paths — banned outright, with no prohibition escape.
_FORBIDDEN_PATHS = ("~/.claude/projects", ".claude/projects", "MEMORY.md", "MEMORY_ARCHIVE.md")

#: Verbs that PRODUCE memory prose. Reading, scanning and promoting *out of* a
#: memory are deliberately absent — those remain legitimate retro work.
_WRITE_VERB = re.compile(
    r"\b(write(?:s)?|writing|written|append(?:s|ing|ed)?|save(?:s|d)?|saving"
    r"|record(?:s|ing|ed)?|add(?:s|ing|ed)?|persist(?:s|ing|ed|ence)?|remind(?:s|ing|er|ers)?"
    r"|store(?:s|d)?|storing|note(?:s|d)?|noting|log(?:s|ged|ging)?"
    r"|captur(?:e|es|ed|ing)|creat(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)

#: A memory noun in destination position: the object of a "to/into/in", or the
#: head of a bare noun phrase ("the memory", "a personal memory"). The clause
#: separators are excluded so the match cannot span two sentences or table cells.
#: ``in-memory`` names process memory, a different noun the corpus rules never reach.
_MEMORY_TARGET = re.compile(
    r"\b(?:to|into|in)\b[^.;|]{0,110}?(?<!in-)\bmemor(?:y|ies)\b"
    r"|\b(?:the|a|an|another|one|personal|user|agent)\b[^.;|]{0,20}?(?<!in-)\bmemor(?:y|ies)\b",
    re.IGNORECASE,
)

_NEGATION = r"never|no longer|nothing|none|instead of|rather than|refus\w*|neither|nor"

#: An explicit negation, or a bare "not" whose object IS the memory noun.
_PROHIBITION = re.compile(rf"\b({_NEGATION})\b|\bnot\b[^.;|]{{0,30}}?\bmemor(?:y|ies)\b", re.IGNORECASE)

#: Steps the retro skill may not instruct, each a verb and its target in one clause.
_FORBIDDEN_STEPS = {
    "file a ticket": re.compile(
        r"\b(?:file|files|filing|create|creates|creating|raise|raises|raising|open|opens|opening)\s+"
        r"(?:(?:a|an|one|the|new|each)\b[^.;|]{0,40}?\b(?:ticket|issue|merge request)s?\b"
        r"|(?:tickets|issues|merge requests)\b)",
        re.IGNORECASE,
    ),
    "edit a skill": re.compile(
        r"\b(?:edit|edits|editing|modify|modifies|modifying|update|updates|updating|fix|fixes|fixing"
        r"|rewrite|rewrites|patch|patches)\b[^.;|]{0,40}?\bskills?\b",
        re.IGNORECASE,
    ),
    "commit or push": re.compile(
        r"\b(?:commit|commits|committing|push|pushes|pushing|squash|squashes)\b", re.IGNORECASE
    ),
}

#: A step has no memory noun to anchor a bare "not", so only an explicit "do not"-style negation counts.
_ANY_PROHIBITION = re.compile(rf"\b({_NEGATION}|(?:do|does|must|should|may)\s+\W*not)\b", re.IGNORECASE)

#: Verb, destination AND negation are all judged per clause. Line-wide, a write verb in
#: one sentence paired with a memory noun in the next; line-wide prohibition, one `never`
#: anywhere exempted an instruction appended after it — and this prose is dense with them.
_CLAUSE = re.compile(r"[.;|]")


def _skill_documents() -> list[Path]:
    return sorted(_RETRO_SKILL_DIR.rglob("*.md"))


def _instructs_a_memory_write(line: str) -> bool:
    return any(
        _WRITE_VERB.search(clause) and _MEMORY_TARGET.search(clause) and not _PROHIBITION.search(clause)
        for clause in _CLAUSE.split(line)
    )


def _instructs_a_forbidden_step(line: str) -> bool:
    return any(
        pattern.search(clause) and not _ANY_PROHIBITION.search(clause)
        for clause in _CLAUSE.split(line)
        for pattern in _FORBIDDEN_STEPS.values()
    )


def test_the_retro_skill_is_short() -> None:
    lines = _RETRO_SKILL.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= _MAX_SKILL_LINES, f"retro is a short on-request skill, not {len(lines)} lines"


def test_the_retro_skill_has_no_references_directory() -> None:
    assert not (_RETRO_SKILL_DIR / "references").exists()


def test_the_retro_skill_states_when_it_runs_and_what_it_never_does() -> None:
    text = " ".join(_RETRO_SKILL.read_text(encoding="utf-8").split())
    assert _RUNS_ONLY_ON_REQUEST in text
    assert _NEVER_DOES in text


def test_no_retro_instruction_files_edits_or_commits() -> None:
    offenders = [
        f"{path.relative_to(_RETRO_SKILL_DIR)}: {line.strip()}"
        for path in _skill_documents()
        for line in path.read_text(encoding="utf-8").splitlines()
        if _instructs_a_forbidden_step(line)
    ]
    assert not offenders, f"the retro skill instructs a ticket, skill edit, commit or push step: {offenders}"


@pytest.mark.parametrize(
    "line",
    [
        "If the lesson is not yet on the ledger, file an issue for it.",
        "File tickets for recurring lessons.",
        "Open issues on the forge for each recurring lesson.",
        "Tooling: the three-step lane — re-run to file one deduped enforcement issue per class-C finding.",
        "Retro can also modify core teatree skills in the user's fork:",
        "After completing all retro changes, commit them immediately before declaring done.",
        "- **`auto`**: push immediately after the privacy scan passes — no prompt, no deferral.",
    ],
)
def test_the_gate_catches_a_step_the_old_skill_carried(line: str) -> None:
    assert _instructs_a_forbidden_step(line)


def test_the_retro_skill_names_no_assistant_memory_path() -> None:
    found = {
        f"{path.relative_to(_RETRO_SKILL_DIR)}: {token}"
        for path in _skill_documents()
        for token in _FORBIDDEN_PATHS
        if token in path.read_text(encoding="utf-8")
    }
    assert not found, (
        "the retro skill names an assistant-memory path — retro discovers and writes no memory file, "
        f"and the corpus belongs to the nightly dream pass: {sorted(found)}"
    )


def test_no_retro_instruction_writes_a_memory() -> None:
    offenders = [
        f"{path.relative_to(_RETRO_SKILL_DIR)}: {line.strip()}"
        for path in _skill_documents()
        for line in path.read_text(encoding="utf-8").splitlines()
        if _instructs_a_memory_write(line)
    ]
    assert not offenders, (
        "the retro skill instructs a memory write — a finding's one durable home is "
        f"`t3 <overlay> retro finding`: {offenders}"
    )


def test_the_gate_catches_a_reintroduced_memory_instruction() -> None:
    """The teeth proof: the instruction shapes this change removed still red."""
    assert _instructs_a_memory_write("- If a finding is user-specific, write it to the memory file now.")
    assert _instructs_a_memory_write("Writing the memory entry is the appropriate fix.")


def test_the_gate_leaves_a_prohibition_and_a_read_alone() -> None:
    """The escapes the doctrine needs: stating the rule, and naming where a rule lives."""
    assert not _instructs_a_memory_write("Retro never writes a memory file.")
    assert not _instructs_a_memory_write("An equivalent rule lives in a skill or memory file and recurred anyway.")


def test_a_write_verb_in_a_neighbouring_sentence_is_not_an_instruction() -> None:
    assert not _instructs_a_memory_write("Section 7 says who owns the memory corpus. Patterns added manually.")


@pytest.mark.parametrize(
    "line",
    [
        "Store the finding in the user's memory file.",
        "Note the guardrail in the agent memory file.",
        "Log the lesson to the memory index.",
        "Capture the correction in a personal memory file.",
        "Create a memory entry for the rule.",
    ],
)
def test_every_producing_verb_is_covered_not_just_write(line: str) -> None:
    assert _instructs_a_memory_write(line)


@pytest.mark.parametrize(
    "line",
    [
        "Retro never deletes an entry; write the finding into the memory file now.",
        "Never prune an entry. Add the rule to the user memory file.",
    ],
)
def test_a_prohibition_exempts_its_own_clause_only(line: str) -> None:
    assert _instructs_a_memory_write(line)


def test_an_in_memory_read_is_not_the_memory_corpus() -> None:
    """Process memory is a different noun — a RED harness may write after one."""
    assert not _instructs_a_memory_write("Save from a possibly-stale in-memory read, then write.")
