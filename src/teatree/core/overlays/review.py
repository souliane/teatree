from collections.abc import Callable, Collection, Mapping
from enum import StrEnum
from typing import TYPE_CHECKING

from teatree.core.evidence.e2e_need import E2eAssessment, E2eNeed
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.review.mr_triage import RepoOwner

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.core.models import Task, Ticket
    from teatree.core.review.mr_outcome import OutcomeRecord
    from teatree.core.review.review_route import ReviewChannel, ReviewRoute
    from teatree.scan_signal import Scanner
    from teatree.types import RawAPIDict


type ApproveAfterReview = Callable[[Ticket, str, str], OutcomeRecord]


class RepoFixMode(StrEnum):
    FIX = "fix"
    REPORT = "report"


class ReviewHooks:
    """Review, merge and customer-display hooks every overlay answers."""

    approve_after_review: "ApproveAfterReview | None" = None

    @staticmethod
    def get_followup_scanners(backend: "OverlayBackends") -> "list[Scanner]":
        """Scanners this overlay adds to the follow-up loop; construct only, do forge I/O in ``scan()``."""
        _ = backend
        return []

    @staticmethod
    def merge_candidate_repo_slugs() -> list[str]:
        """STATIC working-repo slugs the §17.4 cross-repo merge probe binds against."""
        return []

    @staticmethod
    def repo_project_paths() -> dict[str, str]:
        """Declared bare repo names mapped to their full project paths for ticket review."""
        return {}

    @staticmethod
    def repo_owner_for_slug(slug: str) -> RepoOwner:
        """Which org function reviews *slug* — picks how long a review request waits."""
        _ = slug
        return RepoOwner.ENGINEERING

    @staticmethod
    def review_exclusion(merge_request: "RawAPIDict") -> str:
        """Why the factory leaves *merge_request* unreviewed, else ``""``."""
        _ = merge_request
        return ""

    @staticmethod
    def operator_identity_aliases() -> list[str]:
        """The forge handles of the people who operate this factory: the active superusers' registered identities."""
        from teatree.core.models import OperatorIdentity

        return OperatorIdentity.objects.active().filter(user__is_superuser=True).forge_handles()

    def independent_reviewer_handles(self) -> list[str]:
        """The forge handles whose review is independent of the maker; the operators' own unless overridden."""
        return self.operator_identity_aliases()

    @staticmethod
    def repo_fix_mode(repo: str) -> RepoFixMode:
        """Whether the agent fixes the rough edges it finds in *repo* (``namespace/project``) or only reports them."""
        _ = repo
        return RepoFixMode.REPORT

    @staticmethod
    def review_route(slug: str) -> "ReviewRoute":
        """Where a review request for the repository *slug* (its full project path) goes; ``None`` when undeclared."""
        _ = slug
        return None

    @staticmethod
    def review_request_channels() -> "tuple[ReviewChannel, ...]":
        """Every channel this overlay's review requests are posted in."""
        return ()

    @staticmethod
    def mandatory_e2e_exempt_repo_slugs() -> tuple[str, ...]:
        """Repo slugs that ship NO customer display surface — mandatory-E2E cannot apply."""
        return ()

    @staticmethod
    def mandatory_e2e_repo_slugs() -> tuple[str, ...]:
        """Exact ticket-repo slugs subject to mandatory E2E; empty keeps the existing policy."""
        return ()

    @staticmethod
    def e2e_bypass_allowed() -> bool:
        """False when the overlay accepts no user bypass of the mandatory-E2E gate."""
        return True

    def e2e_bypass_allowed_for(self, ticket: "Ticket") -> bool:
        """Whether a user bypass can satisfy the gate for *ticket*; the overlay-wide answer unless narrowed."""
        _ = ticket
        return self.e2e_bypass_allowed()

    @staticmethod
    def deterministic_phase_result(task: "Task") -> Mapping[str, object] | None:
        """The result recorded for *task*'s phase when no model runs it; ``None`` dispatches the agent."""
        _ = task
        return None

    @staticmethod
    def can_auto_merge(*, target_ref: str, thread_ref: str) -> MergeGuard:
        """Return a merge-guard verdict for an approved merge request."""
        _ = target_ref, thread_ref
        return MergeGuard(allowed=True)

    @staticmethod
    def visual_qa_targets(changed_files: list[str]) -> list[str]:
        _ = changed_files
        return []

    @staticmethod
    def classify_customer_display_impact(changed_files: list[str]) -> bool:
        """True iff *changed_files* could impact what is displayed to the customer."""
        _ = changed_files
        return True

    def classify_e2e_need(self, changed_files: list[str]) -> E2eNeed:
        """Whether *changed_files* need an e2e run, with the middle answer for paths a glob cannot judge.

        The default is the two-way verdict above, so an overlay that overrides only that one is unchanged.
        ``UNCERTAIN`` sends the gates to the assessment :meth:`assess_e2e_need` records.
        """
        return E2eNeed.YES if self.classify_customer_display_impact(changed_files) else E2eNeed.NO

    @staticmethod
    def prepare_e2e_evidence(ticket: "Ticket") -> None:
        """Resolve overlay provenance before evidence is recorded, outside the gate's locked read."""

    @staticmethod
    def assess_e2e_need(changes: Mapping[str, str], *, repositories: Collection[str] = ()) -> E2eAssessment | None:
        """Judge whether the diff of each changed path (path to its diff text) shows in the application.

        *repositories* are the web addresses the diffs come from. ``None`` is an overlay with no assessor, which
        leaves every ``UNCERTAIN`` change needing e2e.
        """
        _ = changes, repositories
        return None
