"""PostToolUse and InstructionsLoaded: which skills this session has loaded, with the skills they require."""

from pathlib import Path

from hooks.scripts.engagement import engage, skill_load_activates_teatree
from hooks.scripts.skill_names import normalize_skill_name, resolve_skill_closure, skill_resolves
from hooks.scripts.skill_path_probe import skill_read_from_file, skill_search_dirs
from hooks.scripts.state_files import append_line, ensure_state_dir, read_lines, state_file


def _record_skills(skills_file: Path, existing: set[str], closure: list[str]) -> None:
    """Append the already-resolved *closure* as canonical names, deduped.

    Each name is normalized UP to its fully-qualified form
    (:func:`normalize_skill_name`) before dedup so the persisted ``.skills``
    set stays canonical regardless of whether the source was the
    Skill-tool (already namespaced) or InstructionsLoaded (bare). The caller
    passes the pre-resolved closure (rather than re-resolving inside) so the
    recorded-set resolution happens exactly once per event.
    """
    for resolved in closure:
        name = normalize_skill_name(resolved)
        if name and name not in existing:
            existing.add(name)
            append_line(skills_file, name)


def handle_track_skill_usage(data: dict) -> None:
    """Track which skills are active this session, including their closure.

    A genuinely-loaded skill (Skill tool call or InstructionsLoaded entry)
    is expanded to its resolved ``requires:`` dependency closure before
    being recorded, so the statusline reflects the full active set — not
    just the explicitly tool-invoked name. Suggested-but-not-loaded
    skills are never recorded here.
    """
    session_id = data.get("session_id", "")
    if not session_id:
        return

    ensure_state_dir()
    skills_file = state_file(session_id, "skills")
    existing = {normalize_skill_name(s) for s in read_lines(skills_file)}

    # PostToolUse: single skill from tool_input, or the SKILL.md a session with no Skill tool read
    skill_name = data.get("tool_input", {}).get("skill", "") or skill_read_from_file(
        data, lambda name: skill_resolves(name, skill_search_dirs())
    )
    if skill_name:
        _record_skills(skills_file, existing, resolve_skill_closure([skill_name]))
        if skill_load_activates_teatree([skill_name]):
            engage(session_id)
        return

    # InstructionsLoaded: array of skill objects or skill name strings
    loaded: list[str] = []
    for skill_obj in data.get("skills", []):
        if isinstance(skill_obj, dict):
            name = skill_obj.get("name", "")
        elif isinstance(skill_obj, str):
            name = skill_obj
        else:
            continue
        if name:
            loaded.append(name)
    _record_skills(skills_file, existing, resolve_skill_closure(loaded))
    if skill_load_activates_teatree(loaded):
        engage(session_id)
