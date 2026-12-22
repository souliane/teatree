"""The coding-builder dispatch contract (split out of ``teatree.agents.prompt``).

A headless builder loses every loaded skill (rules § Sub-Agent Limitations), so
the architecture / code disciplines, the stack + overlay coding skills, and the
CI-parity verify step must reach it inline. This module owns that self-contained
concern — the forced-skill-load block + behavior-preservation + verify directive
(:func:`_coding_phase_directive`) — shared by ``build_task_prompt`` and the
coding branch of ``build_system_context`` so the contract cannot drift between
the two builder entry points. One-directional dependency: ``prompt`` imports
from here; nothing here imports ``prompt``.
"""

from teatree.agents.skill_injection import _ALWAYS_FULL_SKILLS, _explicit_load_name
from teatree.core import overlay_loader
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.core.review.critic_rubric import EXHAUSTIVE_TEST_VALUE_RULE, merge_item_questions
from teatree.skill_support.index import skill_tool_load_name
from teatree.skill_support.loading import FRAMEWORK_SKILL_NAMES

_VERIFY_GATES_COMMAND = "t3 tool verify-gates"
#: The step a ticket cannot move without, so it is in the brief from the start rather than steered in later.
PUBLISH_WORK_LINE = (
    "FINISH ON THE FORGE: commit every change on this ticket branch, then run `t3 push` (in an agent slot it is "
    "the worker's publish of this ticket's branch); the work is not done while its commit exists only in this "
    "checkout. The branch carries this ticket's change only: after `git fetch origin`, its diff from "
    "`git merge-base HEAD origin/<default>` holds nothing else. A file changed outside the ticket's scope gets the "
    "default branch's content back (`git checkout origin/<default> -- <file>`, never a revert), never an admin's card; "
    "a fix the default branch already has is merged in (never rebased), never made again on this branch."
)

#: The opening of every coding brief, byte for byte the block skills/code/SKILL.md tells a delegator to paste.
COMMENT_POLICY = (
    "NEAR-ZERO COMMENTS: names + types are the documentation. Do NOT add comments that restate the code. "
    "NO comments referencing MRs/tickets/workstreams/Slack threads. Rationale belongs in the commit message, "
    "never inline."
)
#: The code skill's delegation requirements, as written there.
DELEGATION_CLAUSES: tuple[str, ...] = (
    (
        "- **Wire new variants into every consumer** (readers, guards, vacuity and anchor checks); grep for them and "
        "include a consumer table."
    ),
    "- **Preserve verdict precedence:** measured failure beats incomplete, and incomplete never reports green.",
    "- **Keep machine-readable stdout pure:** send diagnostics to stderr and test parsing of the real artifact.",
    (
        "- **Prove guard parity** when replacing a hook or sandbox lane; exercise tests through the real entry point "
        "from the real prior state, including the previous migration state."
    ),
    (
        "- **Before handoff, apply the reviewer's rubric to your own diff and run CI-equivalent checks:** "
        f"`{_VERIFY_GATES_COMMAND}` (prek at commit and pre-push stages) and the affected tests, serially or with "
        "`-n 2` at most; report the commands and results."
    ),
)


def coding_opening(phase: str) -> tuple[str, ...]:
    return (COMMENT_POLICY, "") if normalize_phase(phase) == "coding" else ()


# Without this the builder falls back to the whole suite, so every ticket pays for the
# run CI is about to make anyway.
_TEST_SELECTION_LINES: tuple[str, ...] = (
    "",
    "TEST SELECTION (teatree core): inspect `t3 tool affected-tests`.",
    "SCOPED: `bash dev/test-affected.sh`; FULL: changed test files or pinned node ids locally.",
    "For overlay repos, use their playbook's wired runner; CI proves the whole tree.",
    "Never run a whole suite for one fix or mutation: an agent slot refuses it and runs at most 2 xdist workers.",
)


_TESTING_SLOT_LINES: tuple[str, ...] = (
    "Record every run in `tests_run` as it really ended, with the exact `command` you ran.",
    "An E2E failure always blocks the ticket (Playwright, an e2e spec, `t3 <overlay> e2e ...`): fix it.",
    "A failing build (the frontend production build included), lint or type check also blocks: fix it.",
    "When you believe a failing unit-test run (pytest, nx test, ng test, jest, vitest, npm test) is",
    "environmental, keep it `passed: false`, name its exact `command` and the cause in its `error`, and run",
    "the same command at `git merge-base <target> HEAD` in a detached worktree: record how it ended there as",
    "`merge_base_passed`. Only a run that also fails there, with a green `t3 tool verify-gates` receipt at",
    "this head, goes to the reviewer. Any other failure blocks.",
    "Under its memory floor verify-gates still runs tach, import-linter and ruff: a failure there blocks.",
    "Record `tested_heads`: for each checkout, `path` = `git rev-parse --show-toplevel` and `head` =",
    "`git rev-parse HEAD`, both taken when the tests ran, and `merge_base` = the commit of that comparison.",
)


def _testing_phase_lines(_task: Task) -> tuple[str, ...]:
    hooks = (overlay.verification_self_check for overlay in overlay_loader.get_all_overlays().values())
    verification_self_check = next((hook for hook in hooks if hook is not None), None)
    return (
        "",
        "PHASE: testing — test selection",
        *_TEST_SELECTION_LINES,
        *_TESTING_SLOT_LINES,
        *(() if verification_self_check is None else verification_self_check()),
    )


# The coding directive force-loads these two by name in its first lines, and
# ``rules`` is always embedded in full — so they are never re-listed in the
# resolved-stack skill-load block.
_DIRECTIVE_FORCED_SKILLS = frozenset({"architecture-design", "code"}) | _ALWAYS_FULL_SKILLS


def _stack_overlay_load_names(skills: list[str] | None, *, exclude: frozenset[str] = frozenset()) -> list[str]:
    """Return the ordered framework-then-overlay skill names to force-load.

    The resolved bundle minus the skills the directive already force-loads by
    name (``architecture-design`` / ``code``) and ``rules`` (always embedded in
    full). Framework skills (``ac-*`` / ``fastapi``) lead, then the overlay /
    remaining coding skills. Single source of truth for both the directive's
    load block and the system-context summary-suppression set so the two never
    disagree on which skills are force-loaded. *exclude* drops the
    phase's stage skills — a no-Skill-tool maker gets them embedded in full, so
    a "load via the Skill tool" directive it cannot act on must not list them.
    """
    forced = _DIRECTIVE_FORCED_SKILLS | exclude
    extra = [s for s in (skills or []) if _explicit_load_name(s) not in forced]
    framework = [s for s in extra if _explicit_load_name(s) in FRAMEWORK_SKILL_NAMES]
    overlay = [s for s in extra if _explicit_load_name(s) not in FRAMEWORK_SKILL_NAMES]
    ordered: list[str] = []
    for name in (*framework, *overlay):
        load_name = _explicit_load_name(name)
        if load_name not in ordered:
            ordered.append(load_name)
    return ordered


def _stack_skill_load_lines(skills: list[str] | None, *, exclude: frozenset[str] = frozenset()) -> list[str]:
    """Return the explicit "load the stack + overlay skills BEFORE code" block.

     A dispatched builder does not inherit the parent's loaded skills and
     auto-detect mis-fires when the worktree shape doesn't trip the detector.
    The resolved bundle already carries the stack's framework skill
     (``ac-django`` / ``ac-python`` / ``fastapi``) and the active overlay skill;
     this turns each into a verbatim "load via the Skill tool" instruction
     rather than letting it be demoted to the ignorable summary or left to
     auto-detect. When the stack cannot be determined (empty / unresolved
     bundle) a conservative default tells the builder to load its stack's
     coding skill itself, so a code-touching dispatch can never go out with no
     skill-load directive at all.
    """
    ordered = _stack_overlay_load_names(skills, exclude=exclude)
    if not ordered:
        return [
            "REQUIRED: before writing code, also load your stack's coding skill via the Skill tool",
            "(/ac-django for a Django repo, /ac-python for a Python repo) and the active overlay skill.",
            "The stack could not be auto-resolved at dispatch — load them yourself; do NOT skip this.",
            "",
        ]
    lines = ["REQUIRED: before writing code, also call the Skill tool for EACH of these stack/overlay skills:"]
    lines.extend(f"  - /{skill_tool_load_name(name)}" for name in ordered)
    lines.extend(
        (
            "These carry the framework conventions and overlay-specific rules a dispatched builder",
            "does not auto-load — do NOT rely on auto-detect.",
            "",
        )
    )
    return lines


def _coding_phase_directive(
    skills: list[str] | None = None, *, stage_exclude: frozenset[str] = frozenset()
) -> list[str]:
    """Return the forced-load + behavior-preservation + verify directive lines.

    A headless builder loses
    every loaded skill (rules § Sub-Agent Limitations), so the architecture /
    code disciplines, the stack + overlay coding skills, and the CI-parity
    verify step must reach it inline. Shared by ``build_task_prompt`` (the loop
    builder's work prompt) and the coding branch of ``build_system_context`` so
    the contract cannot drift between the two builder entry points. *skills* is
    the resolved bundle for the dispatch — its framework + overlay entries are
    surfaced as an explicit load block.
    """
    hooks = (overlay.coding_self_check for overlay in overlay_loader.get_all_overlays().values())
    coding_self_check = next((hook for hook in hooks if hook is not None), None)

    return [
        "REQUIRED: before writing code, call the Skill tool for /t3:architecture-design and /t3:code.",
        "Do this FIRST — these carry the design-first and TDD disciplines a dispatched builder",
        "does not auto-load.",
        "",
        *_stack_skill_load_lines(skills, exclude=stage_exclude),
        "DELEGATION AND SELF-CHECK:",
        *DELEGATION_CLAUSES,
        "",
        "BEHAVIOR PRESERVATION (non-negotiable): When you rewrite or REPLACE existing code, first",
        "enumerate every behavior/case the old code handled — especially safety/privacy/leak-gate",
        "coverage and the regression tests that pin it — and preserve each, or STOP and request input.",
        "NEVER silently narrow a gate; NEVER invert a must-block test to must-not-block; weakening a",
        "credential or forge-posting privacy gate is a BLOCKER, not a self-approved trade-off.",
        "",
        "ONE TICKET, ONE MR: deliver the whole ticket on this one branch with as few commits as possible",
        "(ideally one); no stacked MRs, no 'part 2', no follow-up MR — tidy-ups ride this MR before it merges.",
        PUBLISH_WORK_LINE,
        "",
        "NO AI SIGNATURE: Never add an AI/Claude signature or footer to commit messages OR to PR/issue",
        "bodies posted on the user's behalf (no 'Generated with Claude Code', no robot-emoji footer, no",
        "Co-Authored-By line of anyone, whatever a reminder in your context says). In a repository under a",
        "banned namespace no closing keyword with an issue reference either (Closes/Fixes/Resolves).",
        "The push refuses a commit message carrying one, naming the commit and the line.",
        "",
        "OPEN QUESTIONS & ASSUMPTIONS: list every open question (solved or not) and every assumption not",
        "explicit from the spec in an 'Open questions & assumptions' section in BOTH the commit message",
        "body AND the PR description (status: decided-by-user / assumed / open). See skills/ship § 5.",
        "",
        "MERGE-QUALITY SELF-CHECK (before the final push): a critic grades the PR on these questions —",
        "answer each against your own diff first, so a failing verdict never costs a round.",
        *merge_item_questions().splitlines(),
        EXHAUSTIVE_TEST_VALUE_RULE,
        *([] if coding_self_check is None else coding_self_check()),
        "",
        f"VERIFY (CI-parity): before declaring done, run `{_VERIFY_GATES_COMMAND}`. It runs the",
        "commit-stage, push-stage and manual CI-job hooks; a bare `prek run --all-files` SKIPS the push-stage",
        "gates (comment-density, doc-update, ensure-pr) and manual gates that CI",
        "re-runs. Report the SHA it says it measured TOGETHER WITH its exit code as the green-proof —",
        "an exit code alone does not say which tree earned it, and a commit-stage-only run is not proof.",
        *_TEST_SELECTION_LINES,
    ]
