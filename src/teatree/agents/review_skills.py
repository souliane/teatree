"""Which per-PR review skills a reviewing dispatch loads into its reviewer."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.config import get_effective_settings
from teatree.core.overlay_loader import ticket_repo_is_overlay_own
from teatree.core.review.review_skill_diff import ReviewScopeError, ReviewSkillDiff
from teatree.skill_support.demands import ARCHITECTURAL_REVIEW_SKILL
from teatree.skill_support.index import bare_skill_name, harness_skills_dirs, resolve_skill_md
from teatree.skill_support.inventory import SkillInventoryLoadError, read_skill_manifest

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

#: The general per-PR review skill, loaded when no configured skill covers a changed path.
PER_PR_REVIEW_SKILL = "t3:review"


def configured_review_skill(overlay: str | None = None) -> str:
    return get_effective_settings(overlay).review_skill.strip()


def configured_review_skill_alternates(overlay: str | None = None) -> tuple[str, ...]:
    declared = get_effective_settings(overlay).review_skill_alternates
    return tuple(dict.fromkeys(name.strip() for name in declared if name.strip()))


def accepted_per_pr_review_skills(overlay: str | None = None) -> frozenset[str]:
    """The configured per-PR review skills; empty when ``review_skill`` is unset.

    ``review_skill`` set to the periodic architectural tier is read as the per-PR tier: that skill is a whole-tree
    sweep on a cadence, so it speaks to the tree rather than to the diff a single review is about.
    """
    configured = configured_review_skill(overlay)
    if not configured:
        return frozenset()
    periodic = {ARCHITECTURAL_REVIEW_SKILL, f"t3:{ARCHITECTURAL_REVIEW_SKILL}"}
    primary = PER_PR_REVIEW_SKILL if configured in periodic else configured
    return frozenset({primary, *configured_review_skill_alternates(overlay)} - periodic)


def _review_extensions(skill: str) -> tuple[str, ...]:
    manifest_path = resolve_skill_md(skill, harness_skills_dirs())
    message = f"Could not read the scope of review skill {skill!r}. Check its SKILL.md and retry."
    if manifest_path is None:
        raise ReviewScopeError(message)
    try:
        manifest = read_skill_manifest(manifest_path)
    except SkillInventoryLoadError as exc:
        raise ReviewScopeError(message) from exc
    metadata = manifest.get("metadata", {})
    if not isinstance(metadata, Mapping):
        raise ReviewScopeError(message)
    field = "review-extensions"
    if field not in metadata:
        return ()
    raw = metadata[field]
    extensions = tuple(raw.casefold().split()) if isinstance(raw, str) else ()
    if not extensions or any(not ext.startswith(".") or ext == "." or "/" in ext for ext in extensions):
        msg = f"Review skill {skill!r} must declare {field} as space-separated file extensions, such as '.py .pyi'."
        raise ReviewScopeError(msg)
    return extensions


def _eligible_review_paths(skills: frozenset[str], changed: frozenset[str]) -> dict[str, frozenset[str]]:
    eligible: dict[str, frozenset[str]] = {}
    for skill in sorted(skills):
        extensions = _review_extensions(skill)
        paths = frozenset(path for path in changed if path.casefold().endswith(extensions)) if extensions else changed
        if paths:
            eligible[skill] = paths
    if not eligible:
        if skills != {PER_PR_REVIEW_SKILL}:
            return _eligible_review_paths(frozenset({PER_PR_REVIEW_SKILL}), changed)
        msg = "The general review skill does not cover any changed path."
        raise ReviewScopeError(msg)
    return eligible


@dataclass(frozen=True, slots=True)
class ReviewSkillScope:
    configured: frozenset[str]
    eligible: dict[str, frozenset[str]]

    def dispatch_skills(self) -> list[str]:
        return [bare_skill_name(name) if name == PER_PR_REVIEW_SKILL else name for name in self.eligible]

    def excluded_companions(self, primary: str) -> set[str]:
        candidates = {bare_skill_name(name) for name in (*self.configured, primary) if name}
        kept = {bare_skill_name(PER_PR_REVIEW_SKILL), *(bare_skill_name(name) for name in self.eligible)}
        return candidates - kept


def review_skill_scope(ticket: "Ticket", *, task: "Task | None" = None) -> ReviewSkillScope | None:
    """The review skills that cover the changed paths of *ticket*'s review; ``None`` when none is configured."""
    accepted = accepted_per_pr_review_skills(ticket.overlay or None)
    if not accepted or not ticket_repo_is_overlay_own(ticket):
        return None
    diff = ReviewSkillDiff.read(ticket, task)
    return ReviewSkillScope(accepted, _eligible_review_paths(accepted, diff.paths))
