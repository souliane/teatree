import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.agents.phase_agent_skills import declared_skills_for_phase
from teatree.core.modelkit.phases import normalize_phase
from teatree.skill_support.demands import ARCHITECTURAL_REVIEW_SKILL, BACKLOG_SWEEP_SKILL, DOCS_REFRESH_SKILL
from teatree.skill_support.deps import SkillIndex
from teatree.skill_support.index import DEFAULT_SKILLS_DIR, bare_skill_name, harness_skills_dirs, resolve_skill_md
from teatree.skill_support.loading import SkillLoadingPolicy
from teatree.types import SkillMetadata

if TYPE_CHECKING:
    from teatree.agents.review_skills import ReviewSkillScope
    from teatree.core.models.task import Task

__all__ = [
    "DEFAULT_SKILLS_DIR",
    "ArchitecturalReviewSkillMissingError",
    "active_overlay_companion_skills",
    "active_overlay_pr_review_companion",
    "active_overlay_review_skills",
    "active_overlay_stage_skills",
    "configured_lifecycle_skill",
    "resolve_skill_bundle",
    "resolve_task_skill_bundle",
    "stage_skills_for_dispatch",
]

logger = logging.getLogger(__name__)


def configured_lifecycle_skill(phase: str) -> str:
    if phase == "backlog_sweep":
        return BACKLOG_SWEEP_SKILL
    if phase == "docs_refresh":
        return DOCS_REFRESH_SKILL
    return SkillLoadingPolicy.lifecycle_for_phase(phase)


class ArchitecturalReviewSkillMissingError(RuntimeError):
    """The configured architectural-review skill resolves to no ``SKILL.md``."""


def _active_overlay_config() -> object | None:
    """Return the active overlay's ``config`` instance, or ``None``.

    Hermetic accessor shared by the companion-skill resolvers below: the
    overlay-loader import and ``get_overlay()`` call can each fail in
    pre-bootstrap / test environments without a configured overlay, and the
    caller's contract is to behave as if no overlay declared anything.
    """
    try:
        from teatree.core.overlay_loader import get_overlay
    except Exception:  # noqa: BLE001 — overlay loader may be unavailable pre-bootstrap; degrade to no overlay
        return None
    try:
        overlay = get_overlay()
    except Exception:  # noqa: BLE001 — no configured overlay degrades to no config
        return None
    return overlay.config


def active_overlay_companion_skills() -> list[str]:
    """Return the active overlay's ``companion_skills`` list, or ``[]``.

    Resolved via the normal teatree overlay-discovery chain
    (``T3_OVERLAY_NAME`` env var, then cwd-based discovery). When no overlay
    is reachable — pre-bootstrap, tests without a configured overlay, a
    misconfigured environment — returns ``[]`` so the caller behaves as
    if no companion skills were declared.
    """
    config = _active_overlay_config()
    if config is None:
        return []
    skills = getattr(config, "companion_skills", [])
    if not isinstance(skills, list):
        return []
    return [s for s in skills if isinstance(s, str) and s]


def active_overlay_pr_review_companion() -> str:
    """Return the active overlay's ``pr_review_companion``, or ``""``.

    The reviewer-dispatch companion. When no overlay is reachable
    the caller behaves as if no companion was declared — the reviewer
    sub-agent still loads ``/t3:review`` but no review-quality skill is
    injected. The class-level default is ``""``: an overlay declares its own.
    """
    config = _active_overlay_config()
    if config is None:
        return ""
    value = getattr(config, "pr_review_companion", "")
    return value if isinstance(value, str) else ""


def active_overlay_review_skills() -> list[str]:
    """Return the active overlay's ``get_review_companion_skills()``, or ``[]``.

    The deduped ordered ``[pr_review_companion, *companion_skills]`` a headless
    reviewer must hold. Mirrors :func:`active_overlay_pr_review_companion` but
    returns the full review-skill set so the reviewing-phase bundle AND the
    reviewing-phase system context embed every overlay review skill in full
    rather than demoting them to a one-line summary. When no overlay is
    reachable the caller behaves as if no review companion skills were declared.
    """
    config = _active_overlay_config()
    if config is None:
        return []
    getter = getattr(config, "get_review_companion_skills", None)
    if not callable(getter):
        return []
    try:
        skills = getter()
    except Exception:  # noqa: BLE001 — an unreadable skill list degrades to none
        return []
    if not isinstance(skills, list):
        return []
    return [s for s in skills if isinstance(s, str) and s]


def active_overlay_stage_skills(phase: str) -> list[str]:
    """Return the active overlay's ADDITIONAL skills for *phase*, or ``[]``.

    Reads ``config.get_stage_skills(phase)`` on the ACTIVE overlay only — a
    teatree-core (public repo) dispatch runs under the teatree overlay, whose
    stage map never carries a team overlay's skills, so team-internal skill
    bodies cannot leak into a public-repo work prompt. When no overlay is
    reachable — pre-bootstrap, tests without a configured overlay — returns
    ``[]``. A configured stage skill that resolves to no ``SKILL.md`` in any
    search dir is an operator config error: it is logged (fail loud) but still
    returned, so the requires-chain / preamble path also surfaces it.
    """
    config = _active_overlay_config()
    if config is None:
        return []
    getter = getattr(config, "get_stage_skills", None)
    if not callable(getter):
        return []
    try:
        skills = getter(phase)
    except Exception:  # noqa: BLE001 — an unreadable stage map degrades to none
        return []
    if not isinstance(skills, list):
        return []
    resolved = [s for s in skills if isinstance(s, str) and s]
    _warn_unresolvable_stage_skills(resolved, phase)
    return resolved


def stage_skills_for_dispatch(phase: str) -> list[str]:
    """The overlay's stage skills for *phase*, plus the architectural-review skill.

    ``architectural_review`` is scanner-dispatched, so it appears in neither
    ``SUBAGENT_BY_PHASE`` nor the phase→skill map and ``declared_skills_for_phase``
    declares nothing for it: the configured skill reached the model as prose in the
    task's ``execution_reason`` while its body never entered the bundle. The existing
    stage-skill argument is the seam that puts it there.

    Raises :class:`ArchitecturalReviewSkillMissingError` when the configured name
    resolves to no ``SKILL.md``. The embed drops an unresolvable name in silence, so
    a review dispatched with no guidance at all is the alternative to refusing here.
    """
    from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE, normalize_phase

    stage_skills = active_overlay_stage_skills(phase)
    if normalize_phase(phase) != ARCHITECTURAL_REVIEW_PHASE:
        return stage_skills

    skill = ARCHITECTURAL_REVIEW_SKILL
    if skill in stage_skills:
        return stage_skills
    dirs = _skill_body_dirs()
    if _unresolvable(skill, dirs):
        msg = (
            f"architectural_review_skill {skill!r} resolves to no SKILL.md in {[str(d) for d in dirs]} — "
            "the review would run with no guidance at all. Install it (`t3 setup` provisions every declared "
            "skill dependency) or point the setting at an installed skill."
        )
        raise ArchitecturalReviewSkillMissingError(msg)
    return [*stage_skills, skill]


def _skill_body_dirs() -> list[Path]:
    return harness_skills_dirs()


def _unresolvable(name: str, dirs: list[Path]) -> bool:
    return resolve_skill_md(name, dirs) is None


def _warn_unresolvable_stage_skills(skills: list[str], phase: str) -> None:
    dirs = _skill_body_dirs()
    for name in skills:
        if _unresolvable(name, dirs):
            logger.warning("Stage skill %r for phase %r resolves to no SKILL.md — continuing", name, phase)


@dataclass(frozen=True, slots=True)
class _BundleOptions:
    skill_index: SkillIndex | None = None
    stage_skills: list[str] | None = None
    lifecycle_skill_override: str = ""
    review_scope: "ReviewSkillScope | None" = None


def resolve_skill_bundle(
    *,
    phase: str,
    overlay_skill_metadata: SkillMetadata,
    skill_index: SkillIndex | None = None,
    detection_root: Path | None = None,
    stage_skills: list[str] | None = None,
) -> list[str]:
    """Resolve the phase's skill bundle for a dispatch.

    *stage_skills* threads the dispatch's single ``active_overlay_stage_skills``
    resolution so a dispatch that also builds the prompts does not
    re-resolve (re-warn / re-read SKILL.md) per builder; when absent it is
    resolved here.

    The phase's ``agents/*.md`` declaration is authoritative for the lifecycle
    skills — the same declaration the interactive lane resolves, so a
    headless coding dispatch loads ``architecture-design`` rather than only
    ``code``.
    """
    return _resolve_bundle(
        phase,
        overlay_skill_metadata,
        detection_root,
        _BundleOptions(skill_index, stage_skills, configured_lifecycle_skill(phase) if phase == "docs_refresh" else ""),
    )


def resolve_task_skill_bundle(
    task: "Task",
    *,
    phase: str,
    overlay_skill_metadata: SkillMetadata,
    detection_root: Path | None,
    stage_skills: list[str] | None = None,
) -> list[str]:
    if (canonical := normalize_phase(phase)) == "reviewing":
        from teatree.agents.review_skills import review_skill_scope

        scope = review_skill_scope(task.ticket, task=task)
        if scope is not None:
            return _resolve_bundle(
                canonical,
                overlay_skill_metadata,
                detection_root,
                _BundleOptions(stage_skills=stage_skills, review_scope=scope),
            )
    return resolve_skill_bundle(
        phase=phase,
        overlay_skill_metadata=overlay_skill_metadata,
        detection_root=detection_root,
        stage_skills=stage_skills,
    )


def _resolve_bundle(
    phase: str, overlay_skill_metadata: SkillMetadata, detection_root: Path | None, options: _BundleOptions
) -> list[str]:
    stage_skills = options.stage_skills if options.stage_skills is not None else active_overlay_stage_skills(phase)
    policy = SkillLoadingPolicy()
    scope = options.review_scope
    companion = active_overlay_pr_review_companion()
    blocked = scope.excluded_companions(companion) if scope is not None else set()
    review_skills = scope.dispatch_skills() if scope is not None else active_overlay_review_skills()
    result = policy.select_for_runtime_phase(
        cwd=detection_root,
        phase=phase,
        overlay_skill_metadata=overlay_skill_metadata,
        skill_index=options.skill_index,
        companion_skills=active_overlay_companion_skills(),
        pr_review_companion=companion,
        review_skills=review_skills,
        stage_skills=stage_skills,
        agent_declared_skills=declared_skills_for_phase(phase),
        lifecycle_skill_override=options.lifecycle_skill_override,
    )
    return [skill for skill in result.skills if bare_skill_name(skill) not in blocked]
