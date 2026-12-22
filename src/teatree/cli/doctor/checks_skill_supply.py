"""The skill-supply gates: what the lifecycle dispatches must exist, and be current.

Two failures share one cause — an installed skill is a physical copy of a source
tree, and a copy cannot announce that it went out of date or was never made.

*   :func:`_check_dispatched_overlay_skills` covers ABSENCE at the dispatch site.
    An overlay's ``stage_skills`` / ``companion_skills`` / ``pr_review_companion``
    name skills the lifecycle loads on every ticket that reaches the phase. When
    one resolves to no ``SKILL.md`` the stage loads nothing and says nothing: the
    loader logs a warning nobody reads and the phase proceeds, so the work simply
    happens without the discipline the skill carried. Enumeration comes from the
    overlay config itself — the surface that DECLARES the dispatch — so a skill
    wired in later is gated with no change here. (:mod:`teatree.provisioning.declared`
    covers the same class for ``apm.yml`` / ``pyproject.toml`` / plugin settings;
    an overlay's dispatch map is a fourth declaration surface those readers never see.)
*   :func:`_check_skill_source_drift` covers STALENESS. A merged fix reaches a box
    only when somebody re-installs, and until then nothing anywhere reports the
    gap: a skill fixed at its source would still be followed as it was. Each installed skill is
    judged against the source it was installed from (see
    :mod:`teatree.provisioning.skill_drift`), and absence counts only for skills the
    installer would install: demanded and published.

Both hard-FAIL and name the exact remediation; neither can report silence. A
comparison that cannot be made (no source clone on this box) is a WARN saying so,
never a pass — "it matches" and "I could not check" are different answers.
"""

from pathlib import Path

import typer

from teatree.cli.doctor.crashed_check import crashed_check
from teatree.core.skill_sources import (
    declared_skill_sources,
    demanded_skill_names,
    skill_demands_by_overlay,
    source_drift_gate,
)
from teatree.provisioning.skill_drift import SkillDrift
from teatree.skill_support.installed_folder import removed_copies_record
from teatree.skill_support.ref_validator import (
    canonical_skill_names,
    default_search_dirs,
    plugin_skills_dir,
    resolves_to_canonical,
)

_MAX_NAMED = 8


def _install_dirs() -> list[Path]:
    """Where an outside source's skills install to: the search dirs minus core's own ``skills/``."""
    core = plugin_skills_dir().resolve()
    return [directory for directory in default_search_dirs() if directory.resolve() != core]


def _named(skills: tuple[str, ...]) -> str:
    """The finding's evidence: every name when few, a capped sample when many."""
    if len(skills) <= _MAX_NAMED:
        return ", ".join(skills)
    return f"{', '.join(skills[:_MAX_NAMED])} (+{len(skills) - _MAX_NAMED} more)"


def _dispatched_skills_by_overlay() -> dict[str, list[tuple[str, str]]]:
    return {
        overlay_name: [(demand.source, demand.name) for demand in demands]
        for overlay_name, demands in skill_demands_by_overlay().items()
    }


def _dispatched_skill_gaps() -> list[str]:
    """A FAIL line per dispatched skill that resolves to no installed ``SKILL.md``."""
    canonical = canonical_skill_names(default_search_dirs())
    gaps: list[str] = []
    for overlay_name, declared in sorted(_dispatched_skills_by_overlay().items()):
        for field, skill in declared:
            if resolves_to_canonical(skill, canonical):
                continue
            gaps.append(
                f"FAIL  Overlay {overlay_name} dispatches {skill!r} via {field}, and it resolves to no "
                f"installed skill — the stage loads nothing and continues, so the discipline it carries "
                f"is silently skipped. Fix: install the skill (re-run the team skill install, or "
                f"`t3 setup`), then re-run `t3 doctor check`."
            )
    return gaps


def _unverified_line(drift: SkillDrift) -> str:
    skills = "; ".join(f"{name} ({reason})" for name, reason in drift.unverified)
    return (
        f"WARN  Skill-source drift for {drift.label} is UNVERIFIED for {len(drift.unverified)} skill(s): {skills}. "
        f"Their installed bytes cannot be compared against the source."
    )


def _drift_lines(drift: SkillDrift) -> list[str]:
    """The doctor lines one source's verdict produces — empty when it is clean."""
    lines: list[str] = []
    if drift.unmeasurable:
        lines.append(
            f"WARN  Skill-source drift for {drift.label} is UNVERIFIED: {drift.unmeasurable}. "
            f"Installed skills on this box cannot be compared against their reviewed source."
        )
        return lines
    if drift.stale:
        lines.append(
            f"FAIL  {len(drift.stale)} installed skill(s) differ from {drift.label} at {drift.ref}: "
            f"{_named(drift.stale)}. Installs are physical copies, so a merged fix reaches this box only "
            f"on re-install — until then every agent runs the old instructions. Fix: re-run the skill "
            f"install for this source (`t3 setup`), then re-run `t3 doctor check`."
        )
    if drift.stale_pinned:
        lines.append(
            f"FAIL  {len(drift.stale_pinned)} installed skill(s) differ from the commit apm.yml pins them to "
            f"(read from {drift.label}): {_named(drift.stale_pinned)}. Fix: run `t3 setup` to reinstall the "
            f"pinned skill, then re-run `t3 doctor check`."
        )
    if drift.absent:
        lines.append(
            f"FAIL  {len(drift.absent)} skill(s) demanded here and published by {drift.label} at {drift.ref} are "
            f"not installed: {_named(drift.absent)}. Anything dispatching one of them loads nothing. "
            f"Fix: re-run the skill install for this source, then re-run `t3 doctor check`."
        )
    if drift.unverified:
        lines.append(_unverified_line(drift))
    if drift.collisions:
        lines.append(
            f"WARN  {drift.label} publishes {len(drift.collisions)} skill(s) under a name core ships: "
            f"{_named(drift.collisions)}. Core's copy is the one loaded, so the source's copy is not compared."
        )
    return lines


def _check_dispatched_overlay_skills() -> bool:
    """FAIL when an overlay dispatches a skill that is not installed on this box.

    A read that crashes is a FAIL.
    """
    try:
        gaps = _dispatched_skill_gaps()
    except Exception as exc:  # noqa: BLE001 — a doctor check must never crash the run
        return crashed_check("Dispatched-skill", exc)
    for gap in gaps:
        typer.echo(gap)
    return not gaps


def _check_skill_source_drift() -> bool:
    """FAIL when installed skills no longer match the reviewed source they came from.

    Overlays that declare no skill source are inert here: nothing to compare is a
    genuine empty, unlike a declared source whose clone is missing (a WARN naming
    the reason). A read that crashes is a FAIL.
    """
    try:
        gate = source_drift_gate(search_dirs=_install_dirs(), demanded=demanded_skill_names())
        lines = [line for clone in declared_skill_sources() for line in _drift_lines(gate.measure(clone))]
    except Exception as exc:  # noqa: BLE001 — a doctor check must never crash the run
        return crashed_check("Skill-source drift", exc)
    lines.extend(_removed_copy_lines())
    for line in lines:
        typer.echo(line)
    return not any(line.startswith("FAIL") for line in lines)


def _removed_copy_lines() -> list[str]:
    try:
        removed = removed_copies_record().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [
        f"OK    The last skill install removed the older copy at {path}, which shadowed teatree's copy."
        for path in removed
    ]
