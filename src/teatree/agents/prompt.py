"""Build agent prompts from ticket and task context."""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from teatree.agents.bounded_lines import bounded_head_tail
from teatree.agents.coding_prompt import (
    _VERIFY_GATES_COMMAND,
    _coding_phase_directive,
    _stack_overlay_load_names,
    coding_opening,
)
from teatree.agents.context_budget import MAX_APPEND_BYTES, enforce_budget
from teatree.agents.decision_brief import brief_lines as decision_brief_lines
from teatree.agents.dispatch_preflight import declared_seams_brief_lines, head_state_brief_lines, round_brief_lines
from teatree.agents.envelope_contract import envelope_contract_lines, final_output_reminder_line
from teatree.agents.exhaustion_carryover import exhaustion_carryover
from teatree.agents.owner_stop_salvage import withheld_stop_lines
from teatree.agents.phase_blocks import embedded_intake_survey_json, phase_specific_lines
from teatree.agents.previous_attempt_carryover import previous_attempt_lines
from teatree.agents.result_schema import MAX_NOTES_FOR_NEXT_PHASE, required_evidence_for_phase
from teatree.agents.review_skills import accepted_per_pr_review_skills
from teatree.agents.skill_injection import (
    _ALWAYS_FULL_SKILLS,
    RenderedSkills,
    _explicit_load_name,
    _is_stack_skill,
    _read_skill_contents,
    render_scoped_skills,
)
from teatree.agents.stage_skill_prompt import stage_precedence_line, stage_skills_present
from teatree.agents.testing_findings_brief import carried_findings_lines
from teatree.core.modelkit.hold_the_line import HOLD_THE_LINE_TEXT
from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import SessionCommand, Task, Ticket
from teatree.core.models.review_target import assigned_reviewer_identity_for
from teatree.core.models.task_handoff import dispatch_reason
from teatree.utils.url_slug import PlaceholderLink

# Symmetric to the reviewer set: a headless BUILDER loses every loaded skill, so
# the enumerate-and-preserve architecture pass must embed in full, not be demoted.
_CODING_PHASE_ALWAYS_FULL = frozenset({"architecture-design"})


_MAX_PARENT_SUMMARY_LEN = 2000
_MAX_NOTE_LEN = 400

# A quarter of the system-context budget keeps the work prompt small beside the skill append.
_MAX_TICKET_CONTEXT_BYTES = MAX_APPEND_BYTES // 4

_SURVEY_POINTER = "the intake landscape survey (re-derive with `t3 <overlay> workspace landscape`)"
# Worded like skill_assurance's recovery directive: a harness without the Skill tool reads the file.
_SKILLS_POINTER = "the full skill — load it with the Skill tool (a harness without one: Read skills/<skill>/SKILL.md)"
_PARENT_POINTER = "the parent task's recorded result"
_HANDOFF_POINTER = "Complete predecessor result (source of truth): "
_OWNER_KINDS = ", ".join(ADMIN_RAISABLE_DECISIONS)
_OWNER_STOP_LINES = (
    "1. Check what has been done so far (git log, existing code, PR status)",
    "2. Identify what remains to be done",
    "3. If you can proceed (code, test, fix) — do it",
    f"4. If only the owner can decide ({_OWNER_KINDS}; an access or permission grant is credentials),",
    '   STOP: set "needs_user_input": true, "user_input_kind": "<kind>", "user_input_checked": ["<fact>"]',
    '   (every fact you checked first), "user_input_reason": "<one question ending in ?>" and a',
    '   "user_input_card" (see the envelope contract) in your JSON result.',
    "   Decide everything else yourself: a gate refusal, a red check or a spent budget is yours.",
)
_VERIFY_GATES_LINES = (
    f"5. Before declaring done, run the FULL CI-equivalent local gate set: `{_VERIFY_GATES_COMMAND}`.",
    "   It runs the commit-stage, push-stage and manual CI-job hooks; a bare `prek run --all-files`",
    "   SKIPS the push-stage and manual gates CI re-runs. Report the SHA it says it measured TOGETHER",
    "   WITH its exit code — an exit code alone does not say which tree earned it. To bind the run to",
    "   a specific head: `t3 tool verify-gates --expect-sha <head>`.",
)
_WRAP_UP_LINES = (
    "When done, run /t3:next to wrap up (the result envelope + a summary).",
    "/t3:next is a convenience, not the contract: the envelope below is required either way,",
    "so emit it yourself whenever /t3:next is unavailable or does not run.",
)


def _parent_result_summary(task: Task) -> str:
    """Return a compact summary from the parent task's last attempt result."""
    from teatree.core.overlay_loader import get_all_overlays

    parent_result_brief = next(
        filter(None, (overlay.parent_result_brief for overlay in get_all_overlays().values())),
        None,
    )
    parent = task.parent_task
    if parent is None:
        return ""
    last_attempt = parent.attempts.effective().order_by("-pk").first()
    if last_attempt is None:
        return ""
    result = last_attempt.result if isinstance(last_attempt.result, dict) else {}
    parts = _notes_for_this_phase(result.get("notes_for_next_phase"))
    if summary := str(result.get("summary", "")):
        parts.append(f"Summary: {summary[:_MAX_PARENT_SUMMARY_LEN]}")
    if files := result.get("files_modified"):
        parts.append(f"Files modified: {', '.join(str(f) for f in files[:20])}")
    if steps := result.get("next_steps"):
        parts.append(f"Next steps: {', '.join(str(s) for s in steps[:10])}")
    return "\n".join(parts) if parent_result_brief is None else parent_result_brief(task, parts, result)


def _notes_for_this_phase(notes: object) -> list[str]:
    if not isinstance(notes, list) or not notes:
        return []
    return [
        "Notes the previous phase left for this one (read them first, and re-check each before relying on it):",
        *(f"- {str(note)[:_MAX_NOTE_LEN]}" for note in notes[:MAX_NOTES_FOR_NEXT_PHASE]),
    ]


def _task_header_lines(task: Task, extra: dict) -> list[str]:
    """Return the ticket/issue/title/labels/phase/reason header lines."""
    from teatree.core.overlay_loader import get_all_overlays

    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in get_all_overlays().values())),
        None,
    )
    ticket: Ticket = task.ticket
    lines = [f"Work on ticket {ticket.ticket_number}."]
    if PlaceholderLink.in_text(ticket.issue_url):
        lines.append("Issue: none (internal factory work); cite no issue link in a commit, title or description.")
    elif ticket.issue_url:
        lines.append(f"Issue: {ticket.issue_url}")
    if title := extra.get("issue_title"):
        if untrusted is None:
            lines.append(f"Title: {title}")
        else:
            lines.extend(("Title:", untrusted.fence("ticket title", str(title))))
    if labels := extra.get("labels"):
        if untrusted is None:
            lines.append(f"Labels: {', '.join(labels)}")
        else:
            lines.extend(("Labels:", untrusted.fence("ticket labels", ", ".join(labels))))
    if task.phase:
        lines.append(f"Current phase: {task.phase}")
    if reason := dispatch_reason(task):
        lines.append(f"Reason: {reason}")
    lines.extend(carried_findings_lines(task))
    return lines


def _ticket_context_lines(ticket: Ticket) -> list[str]:
    from teatree.core.overlay_loader import get_all_overlays

    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in get_all_overlays().values())),
        None,
    )
    entries = ticket.context.strip().splitlines()
    if not entries:
        return []
    pointer = f"`t3 <overlay> ticket context show {ticket.pk}`"
    return [
        "",
        f"Ticket context (durable knowledge store; full text: {pointer}):",
        *(
            bounded_head_tail(entries, max_bytes=_MAX_TICKET_CONTEXT_BYTES, pointer=pointer)
            if untrusted is None
            else (
                untrusted.fence(
                    "ticket context",
                    "\n".join(bounded_head_tail(entries, max_bytes=_MAX_TICKET_CONTEXT_BYTES, pointer=pointer)),
                ),
            )
        ),
    ]


def build_task_prompt(
    task: Task,
    *,
    skills: list[str] | None = None,
    stage_skills: list[str] | None = None,
    directions: tuple[str, ...] | None = None,
) -> str:
    """Build a work prompt for a headless agent.

    *skills* is the resolved skill bundle for the dispatch; on the coding phase
    its framework + overlay entries are injected as an explicit skill-load
    block so a code-touching dispatch never relies on auto-detect.
    *stage_skills* threads the dispatch's single overlay stage-skill resolution
    so this builder reuses it rather than re-resolving.
    """
    from teatree.core.overlay_loader import get_all_overlays

    cold_review = next(filter(None, (overlay.cold_review for overlay in get_all_overlays().values())), None)

    ticket: Ticket = task.ticket
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}

    lines = [*coding_opening(task.phase), *_task_header_lines(task, extra)]
    lines.extend(_format_pr_context(extra))
    carryover = exhaustion_carryover(task)
    if cold_review is None or not cold_review.is_cold_review(task.phase):
        lines.extend(_ticket_context_lines(ticket) if carryover is None else carryover.lines(ticket))
    words = SessionCommand.words_for_the_next_run(task) if directions is None else directions
    if words:
        lines.extend(
            ("", "Instructions given to this task so far. Keep following them and name each ID in `decisions`.", *words)
        )

    lines.extend((*previous_attempt_lines(task), *withheld_stop_lines(task)))
    lines.extend(
        ("", "Instructions:", *_OWNER_STOP_LINES, *_VERIFY_GATES_LINES, final_output_reminder_line(task.phase))
    )

    if normalize_phase(task.phase) == "coding":
        present = stage_skills_present(task, skills or [], configured=stage_skills)
        stage_exclude = frozenset(_explicit_load_name(s) for s in present)
        lines.extend(
            (
                "",
                "PHASE: coding",
                *head_state_brief_lines(task),
                *round_brief_lines(task),
                *declared_seams_brief_lines(task),
                *_coding_phase_directive(skills, stage_exclude=stage_exclude),
            )
        )

    return "\n".join(lines)


def _review_phase_scoping(skills: list[str], overlay: str | None) -> tuple[set[str], set[str]]:
    """Return ``(primary_review_skills, explicit_load_skills)`` for the reviewing phase.

    A ``claude -p`` headless reviewer does not auto-call the Skill tool, so the
    overlay's review conventions must reach it inline. The active overlay's
    review-skill set (``[pr_review_companion, *companion_skills]``) is split per
    the token budget: the PRIMARY review skill (first entry) embeds IN FULL; any
    additional review companion skills get a verbatim "Load /<skill> via the
    Skill tool BEFORE reviewing" instruction rather than being demoted to a
    companion line.
    Only the review skills actually present in *skills* are scoped, so a
    companion that failed to resolve is not surfaced as required.
    """
    from teatree.agents.skill_bundle import active_overlay_review_skills

    configured = sorted(accepted_per_pr_review_skills(overlay))
    review_skills = [s for s in dict.fromkeys([*configured, *active_overlay_review_skills()]) if s in skills]
    primary = set(review_skills[:1])
    return primary, set(review_skills[1:]) - primary


def required_skill_delivery(
    phase: str,
    skills: list[str],
    *,
    lifecycle_skill: str,
    stage_skills: list[str],
    overlay: str | None = None,
) -> tuple[set[str], set[str]]:
    """Return only the skills this phase's prompt actually promises to deliver.

    The generic companion summary is optional. A full body or a forced Skill-tool
    directive is not: either missing one makes the dispatch contract false. A
    stack skill is a forced directive in every phase unless it is embedded in full.
    """
    stack = {name for name in skills if _is_stack_skill(name)}
    if not lifecycle_skill and not stage_skills:
        # build_system_context takes its all-inline path without a lifecycle
        # or stage skill, including reactive phases with no _PHASE_TO_SKILL mapping.
        return set(skills) - stack, stack
    full = ({lifecycle_skill} if lifecycle_skill else set()) | set(stage_skills)
    full |= {name for name in skills if _explicit_load_name(name) in _ALWAYS_FULL_SKILLS}
    explicit: set[str] = set()
    normalized = normalize_phase(phase)
    if normalized == "coding":
        full |= set(_CODING_PHASE_ALWAYS_FULL)
        explicit = {"architecture-design", "code", *_stack_overlay_load_names(skills, exclude=frozenset(stage_skills))}
    elif normalized == "reviewing":
        review_full, explicit = _review_phase_scoping(skills, overlay)
        full |= {name for name in review_full if name in skills}
    return full, explicit | (stack - full)


def _assigned_reviewer_identity(task: Task) -> str:
    """The identity *task*'s envelope example must show, or ``""`` for every other phase.

    Keyed on the evidence schema rather than a fourth hand-written list of reviewing phases
    (is the cost of the three that already disagree).
    """
    if "review_verdict" not in required_evidence_for_phase(task.phase):
        return ""
    return assigned_reviewer_identity_for(task)


@dataclass(frozen=True, slots=True)
class _ContextRequest:
    task: Task
    skills: list[str]
    lifecycle_skill: str
    stage_skills: list[str] | None


def build_system_context(
    task: Task,
    *,
    skills: list[str],
    lifecycle_skill: str = "",
    stage_skills: list[str] | None = None,
    handoff: Path | None = None,
) -> str:
    """Build the system context for headless (SDK) execution.

    When *lifecycle_skill* or a stage skill is present, only those, the stage
    skills' direct ``requires`` and rules are embedded in full; companion skills
    get a one-line summary to save tokens. On the reviewing phase the active overlay's primary review skill
    is additionally embedded in full, and any remaining
    overlay review companion skills get a verbatim "load before reviewing"
    instruction, so a reviewer reviews WITH the overlay's conventions.
    *stage_skills* threads the dispatch's single overlay stage-skill resolution
    so this builder reuses it rather than re-resolving. *handoff* is the predecessor
    handoff file this dispatch delivered; its pointer is appended once the budget is applied.

    Assembled STABLE-FIRST — the fixed framing and the ~96 KB skill block lead,
    the per-task identity and prior-task result trail. Prompt caching on this lane
    is CLI-internal and exposes no ``cache_control`` surface, so prefix stability
    is the only lever teatree has over the hit rate (see
    ``_runner_options._build_options``); leading with the task identity diverges
    the cached prefix at line 2 and re-processes the whole skill block uncached on
    every dispatch. Mirrors the eval lane, which already leads with the stable
    ``SKILL_BUNDLE_FRAMING``.
    """
    return _render_system_context(_ContextRequest(task, skills, lifecycle_skill, stage_skills), handoff=handoff)


def _skill_content(request: _ContextRequest, stage_present: list[str], stage_exclude: frozenset[str]) -> RenderedSkills:
    skills, lifecycle_skill = request.skills, request.lifecycle_skill
    if not skills:
        return RenderedSkills("")
    if not (lifecycle_skill or stage_present):
        return RenderedSkills(_read_skill_contents(skills))
    # Stage skills embed IN FULL — a no-Skill-tool maker cannot load them
    # by reference, so they are primary alongside the lifecycle skill.
    primary_skills = {lifecycle_skill, *stage_present} - {""}
    explicit_load_skills: set[str] | None = None
    suppress_names: set[str] | None = None
    phase = normalize_phase(request.task.phase)
    if phase == "reviewing":
        review_primary, explicit_load_skills = _review_phase_scoping(skills, request.task.ticket.overlay or None)
        primary_skills |= review_primary
    elif phase == "coding":
        # Embed the architecture pass in full (see _CODING_PHASE_ALWAYS_FULL),
        # not a companion line the builder would skip.
        primary_skills |= _CODING_PHASE_ALWAYS_FULL
        # The directive force-loads the stack + overlay skills;
        # drop them from the ignorable summary so it cannot contradict it.
        # Stage skills are primary/full-embed, so excluded from the block.
        suppress_names = set(_stack_overlay_load_names(skills, exclude=stage_exclude))
    return render_scoped_skills(
        skills,
        primary_skills=primary_skills,
        explicit_load_skills=explicit_load_skills,
        suppress_names=suppress_names,
    )


def _render_system_context(request: _ContextRequest, *, handoff: Path | None) -> str:
    from teatree.core.overlay_loader import get_all_overlays

    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in get_all_overlays().values())),
        None,
    )

    task, skills = request.task, request.skills
    lines = [*coding_opening(task.phase), "You are a TeaTree headless agent executing a task."]

    if untrusted is not None:
        lines.append(untrusted.standing_line)
    lines.extend(("", HOLD_THE_LINE_TEXT))

    stage_present = stage_skills_present(task, skills, configured=request.stage_skills)
    stage_exclude = frozenset(_explicit_load_name(s) for s in stage_present)

    skill_content = _skill_content(request, stage_present, stage_exclude)
    if skill_content.text:
        lines.extend(("", "# Loaded Skills", "", skill_content.text))
        if stage_present:
            lines.extend(("", stage_precedence_line(stage_present)))

    lines.extend(decision_brief_lines(task.ticket))
    lines.extend(
        (
            "",
            "# Context Budget",
            "- Truncate file reads to relevant sections; skip full large files.",
            "- Limit git diff output to 200 lines; use --stat for overview first.",
            "- Summarize tests; omit full logs.",
            "",
            "# Authored Output — Be Concise",
            ("- Use concise bullets, no prose, for commits, PRs, reviews, code comments, and Slack."),
            "- Comment only the non-obvious *why*; never narrate the *what* the code already shows.",
            "- Be RIGHT but concise: trim words, never a load-bearing fact, decision, or caveat.",
            "",
            *_WRAP_UP_LINES,
            *envelope_contract_lines(task.phase, reviewer_identity=_assigned_reviewer_identity(task)),
            "",
            "If only the owner can decide, stop and emit:",
            '  {"summary": "...", "needs_user_input": true, "user_input_kind": "<kind>",',
            '   "user_input_checked": ["<fact you checked>"], "user_input_reason": "...", "user_input_card": {...}}',
        ),
    )

    phase_lines = phase_specific_lines(task, skills, stage_exclude=stage_exclude)
    fenced_tail: list[str] = []
    token_lines: list[str] = []
    if untrusted is not None:
        phase_lines, fenced_tail = untrusted.defer_fences(phase_lines)
        token_lines = untrusted.run_token_lines()
    lines.extend(phase_lines)

    lines.extend(("", f"Task ID: {task.pk}", f"Ticket: {task.ticket.ticket_number}", *token_lines, *fenced_tail))

    parent_summary = _parent_result_summary(task)
    if parent_summary:
        lines.extend(("", "# Prior Task Result", "", parent_summary))
    pointer = "" if handoff is None else f"\n\n{_HANDOFF_POINTER}{handoff}"
    # Appended after bounding, so the backstop's tail cut of an unregistered overflow can never drop it.
    bounded = enforce_budget(
        "\n".join(lines),
        _budget_blocks(embedded_intake_survey_json(task), parent_summary, skill_content, stage_exclude),
        max_bytes=MAX_APPEND_BYTES - len(pointer.encode()),
    )
    return bounded + pointer


def _budget_blocks(
    survey: str, parent_summary: str, skills: RenderedSkills, stage_names: frozenset[str]
) -> Iterator[tuple[str, str]]:
    """Offer the most replaceable context first, keeping configured step bodies whole whenever they fit."""
    yield survey, _SURVEY_POINTER
    if not stage_names:
        yield skills.text, _SKILLS_POINTER
        yield parent_summary, _PARENT_POINTER
        return
    yield skills.companions, "the optional skill descriptions in the skill directory"
    yield parent_summary, _PARENT_POINTER
    # The renderer supplies the exact bodies. A skill can contain headings that look like another skill.
    for protected in (False, True):
        for name, body in reversed(skills.bodies):
            if (name in stage_names) == protected:
                yield body, _SKILLS_POINTER


type _TicketExtra = dict[str, object]
type _PrDict = dict[str, object]


def _format_pr_context(extra: _TicketExtra) -> list[str]:
    from teatree.core.overlay_loader import get_all_overlays

    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in get_all_overlays().values())),
        None,
    )
    prs = extra.get("prs", {})
    if not isinstance(prs, dict) or not prs:
        return []
    lines = ["", "Open pull requests:"]
    for raw_pr in prs.values():
        if not isinstance(raw_pr, dict):
            continue
        pr = cast("_PrDict", raw_pr)
        url = pr.get("url", "")
        pr_title = pr.get("title", "")
        draft = " (draft)" if pr.get("draft") else ""
        pipeline = pr.get("pipeline_status", "")
        pipeline_info = f" — pipeline: {pipeline}" if pipeline else ""
        lines.append(f"  - {url}{draft}{pipeline_info}")
        if pr_title:
            if untrusted is None:
                lines.append(f"    {pr_title}")
            else:
                lines.extend(("    title:", untrusted.fence("pull request title", str(pr_title))))
    return lines
