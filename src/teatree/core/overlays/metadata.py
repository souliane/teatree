from typing import TYPE_CHECKING

from teatree.core.overlay_name_resolution import overlay_name_of
from teatree.types import SkillMetadata, ToolCommand, ValidationResult

if TYPE_CHECKING:
    from collections.abc import Mapping

    from teatree.config.settings import UserSettings
    from teatree.core.models.ticket import Ticket


class MetadataHooks:
    """MR/PR metadata hooks every overlay answers: titles, validation, mandatory description sections."""

    DEFAULT_WORK_ITEM_RETURN_LINES: tuple[str, ...] = ()
    #: Paths a run records its own results in: a commit changing only these keeps the self-review current.
    self_review_neutral_paths: tuple[str, ...] = ()

    def work_item_return_lines(self) -> tuple[str, ...]:
        return self.DEFAULT_WORK_ITEM_RETURN_LINES

    def validate_pr(
        self, title: str | None, description: str, *, require_sections: bool = True, repo: str = ""
    ) -> ValidationResult:
        """Reject a non-conforming MR title/description.

        The title unless ``None`` (an edit that leaves it), and the first line when
        ``mr_description_first_line_check`` is on, must match the effective
        ``mr_title_regex``; the description must carry a What/Why header plus every section declared in
        :meth:`get_required_description_sections`. A real gate, not a no-op.

        ``require_sections=False`` skips the required-section check for a
        title-only update, whose description is not being modified — the
        title/first-line/What-Why checks still run.

        ``repo`` is the MR's TARGET repo slug, so an overlay whose rules mirror a
        CI job only some of its repos run can scope the verdict to those repos.
        Overlay OWNERSHIP is a wider relation than METADATA POLICY: a repo can
        sit in an overlay's workspace yet grade its own MR titles by its own
        convention, and grading it under the overlay's rules then rejects titles
        its own CI accepts. Blank means the target is unresolved (the cwd-keyed
        path), where the full policy applies so scoping cannot fail open; the
        scope is :meth:`~teatree.config.repos_row.DeclaredRow.governs_mr_metadata`.
        """
        from teatree.config.repos_row import governs_mr_metadata
        from teatree.core.review.mr_metadata import validate_mr_metadata

        if not governs_mr_metadata(repo):
            return {"errors": [], "warnings": []}
        settings = self._settings()
        errors = validate_mr_metadata(
            title,
            description,
            self.title_regex(),
            first_line_check=settings.mr_description_first_line_check,
            required_sections=self.get_required_description_sections() if require_sections else None,
            written_sections=self.get_written_description_sections() if require_sections else None,
        )
        return {"errors": errors, "warnings": []}

    def title_regex(self) -> str:
        """The ``mr_title_regex`` this overlay grades a title by, its environment layer included."""
        return self._settings().mr_title_regex

    def _settings(self) -> "UserSettings":
        from teatree.config import get_effective_settings

        return get_effective_settings(overlay_name_of(self) or None, apply_env=True)

    def deny_list_line(self, tool_name: str, tool_input: "Mapping[str, object]", cwd: str = "") -> str | None:  # noqa: PLR6301, ARG002 — overlay hook default: instance method by contract; args consumed by per-overlay overrides
        """The admins' deny-list line the call crosses, ``""`` for none, ``None`` when the overlay keeps no list."""
        return None

    def get_required_description_sections(self) -> list[str]:
        """MR-description sections required beyond What/Why: the instance's ``mr_description_sections``.

        The generator emits those the change's own text need not write, and :meth:`validate_pr` flags any missing.
        """
        return list(self.get_description_section_defaults())

    def get_written_description_sections(self) -> list[str]:
        """The sections the change's own text must write, never filled in: those declared with an empty line."""
        return [section for section, line in self.get_description_section_defaults().items() if not line]

    def get_filled_description_sections(self) -> list[str]:
        """The required sections the generator fills in when a text lacks one: every one the change need not write."""
        written = set(self.get_written_description_sections())
        return [section for section in self.get_required_description_sections() if section not in written]

    def get_description_section_defaults(self) -> dict[str, str]:
        """Each required section with the line written when the change has nothing for it, ``""`` for none."""
        from teatree.config import get_effective_settings

        return dict(get_effective_settings(overlay_name_of(self) or None).mr_description_sections)

    def finalize_description(self, description: str, *, ticket: "Ticket", repo: str) -> str:  # noqa: PLR6301, ARG002 — overlay hook default: instance method by contract; args consumed by per-overlay overrides
        """Last edit of a generated MR description, after every section is in; default none.

        Called by the three description builders (the ship runner, its preview and the
        no-orphan hook) once the standard sections and any recorded evidence are in.
        ``repo`` is the MR's target repo slug, so an overlay can limit an addition to the
        repos whose CI reads it. A returned description replaces the generated one; return
        it unchanged when there is nothing to add.
        """
        return description

    def build_pr_title(self, *, branch: str, subject: str, body: str, issue_url: str) -> str:  # noqa: PLR6301, ARG002 — overlay hook default: instance method by contract; args consumed by per-overlay overrides
        """Produce the PR title from structured data instead of copying the subject.

        Default returns ``subject``. An overlay enforcing a title grammar
        overrides this to assemble a canonical title from ``branch`` /
        ``subject`` / ``issue_url`` so a non-canonical subject never reaches the MR.
        """
        return subject

    def get_followup_repos(self) -> list[str]:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return []

    def get_issue_repos(self, issue_url: str) -> list[str]:
        """Optional repo hint for an issue; an empty answer leaves the repositories to the agent."""
        del self, issue_url
        return []

    def get_issue_tracker_projects(self) -> list[str]:
        """Forge projects, beyond the owned repos, whose issues this overlay reads (a separate tracker)."""
        del self
        return []

    @staticmethod
    def choose_filing_repo(*, title: str, body: str, candidates: tuple[str, ...]) -> str:
        """The repo a work item is filed in, one of *candidates* (the overlay's owned repos, never empty).

        Default is the first. An overlay overrides this to route by the item's text and returns one
        candidate verbatim, or raises ``WorkItemFilingError`` naming the candidates when the text does not decide.
        """
        del title, body
        return candidates[0]

    def get_skill_metadata(self) -> SkillMetadata:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return {}

    def get_ci_project_path(self) -> str:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return ""

    def get_e2e_config(self) -> dict[str, str]:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return {}

    def detect_variant(self) -> str:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return ""

    def get_tool_commands(self) -> list[ToolCommand]:  # noqa: PLR6301 — overlay hook default; overridden per-overlay on the instance
        return []
