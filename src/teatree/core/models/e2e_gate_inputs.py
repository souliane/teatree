from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.modelkit.e2e_lane import SPEC_TARGETS
from teatree.core.models.e2e_blocked_outside import blocked_outside_at
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun

if TYPE_CHECKING:
    from teatree.core.modelkit.e2e_lane import SpecLeg
    from teatree.core.models.ticket import Ticket


@dataclass(frozen=True, slots=True)
class GateInputs:
    """The mandatory-E2E gate's inputs, resolved once and passed as a unit.

    ``display_impacting`` is the overlay's verdict over ``changed_files`` —
    ``False`` when the ticket's repo is explicitly exempt or outside a declared scope,
    otherwise the per-path classifier's answer, and ``True`` when the diff could
    not be read (``unread_diff`` then says why); ``head_sha`` is the reviewed
    tree the evidence/bypass bind to. ``bypass_allowed`` is ``False`` when the
    overlay accepts no user bypass, which leaves evidence as the only satisfier. ``counting`` names the environments
    a changed spec's run counts on.
    """

    ticket: "Ticket"
    changed_files: list[str]
    head_sha: str
    display_impacting: bool
    unread_diff: str = ""
    unread_requirements: str = ""
    bypass_allowed: bool = True
    uncertain: bool = False
    required_legs: "tuple[SpecLeg, ...]" = ()
    assessed_reason: str = ""
    frontend: bool = False
    repo_slug: str = ""
    request_id: int = 0
    repo_host: str = ""
    counting: frozenset[str] = SPEC_TARGETS

    @property
    def requires_evidence(self) -> bool:
        return bool(self.display_impacting or self.required_legs or self.unread_requirements)

    @property
    def required_specs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(leg.spec for leg in self.required_legs))

    @property
    def lacks_a_spec(self) -> bool:
        """A runtime frontend change that adds or edits no e2e spec: no run of an existing spec can stand for it."""
        return self.frontend and not (self.required_legs or self.unread_requirements)

    def uncovered_legs(self) -> "tuple[SpecLeg, ...]":
        return E2eMandatoryRun.uncovered_legs(
            self.ticket, self.head_sha, self.required_legs, repo_slug=self.repo_slug, host=self.repo_host
        )

    def legs_context(self) -> str:
        """The changed specs and whether each one's tenant and environment has a green published run, else ``""``."""
        if self.unread_requirements:
            return f"Required E2E tenant and environment unavailable: {self.unread_requirements}"
        if not self.required_legs:
            return ""
        missing = set(self.uncovered_legs())
        lines = (f"- {leg.label}: {'MISSING' if leg in missing else 'covered'}" for leg in self.required_legs)
        return "Changed e2e specs, each needing a green published run on its tenant and environment:\n" + "\n".join(
            lines
        )

    def evidence_serves(self, *, blocked_lifts: bool = True) -> bool:
        """Whether a read diff needs no run or a green published run covers it; no waiver is read or spent."""
        return not (self.unread_diff or self.unread_requirements) and self.passes_without_bypass(
            blocked_lifts=blocked_lifts
        )

    def passes_without_bypass(self, *, blocked_lifts: bool = True) -> bool:
        """True iff the gate passes without needing to consume a bypass.

        The cheap, most-permissive short-circuits first: not display-impacting or
        green evidence at the reviewed tree. An e2e blocked outside the factory lifts it only where *blocked_lifts*.
        """
        if self.unread_requirements:
            return False
        if not self.requires_evidence:
            return True
        if self.lacks_a_spec:
            return False
        if E2eMandatoryRun.has_green_evidence(
            self.ticket, self.head_sha, legs=self.required_legs, repo_slug=self.repo_slug, host=self.repo_host
        ):
            return True
        if self.frontend or self.required_legs or not blocked_lifts:
            return False
        return (
            blocked_outside_at(self.ticket, self.head_sha, repo_slug=self.repo_slug, request_id=self.request_id)
            is not None
        )
