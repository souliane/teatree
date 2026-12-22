"""The ONE factory-intake decision function, evaluated top-down: the factory works only what is assigned to it alone.

Every issue-intake path answers to this table, first match wins:

1. ``needs-triage`` present -> IGNORE (maintainer hold).
2. One of the overlay's ``exclude_labels`` present -> IGNORE (operator hold).
3. The row is an umbrella/epic tracking parent -> IGNORE.
4. An active ticket / claim / open merge request already exists -> IGNORE (work exists).
5. Not assigned to the factory identity alone -> IGNORE: unassigned, or held by anyone else, is not the factory's.
6. Assigned to the factory identity alone -> ACT. The assignment is the start approval.

Who filed the issue never enters the table, so the owner's login aliases admit nothing.
Which issue is taken next is :mod:`~teatree.core.intake.queue_order`, never this table.

Rules 1 and 2 are the same kind of thing — a label the human applied to withhold an issue — so they sit together,
above every reason to act. They keep separate verdicts because ``needs-triage`` is a shipped convention and the
denylist is per-overlay data, and the log line has to say which one held the issue.

The umbrella rule sits above "work exists" because umbrella-ness is a property of the ROW, not of what has happened to
it. The facts the caller must supply are the ones this module cannot compute cheaply: *work_exists* (the ticket /
marker / read-back probe) and *assigned_to_factory* (:func:`assigned_alone_to`). The payload gives the rest.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from teatree.config import get_effective_settings
from teatree.core import overlay_loader
from teatree.core.intake.forge_payload import body_of, login_of
from teatree.core.intake.label_admission import excluded, payload_labels
from teatree.core.intake.standing_start import standing_start_label
from teatree.core.intake.umbrella import umbrella_reason
from teatree.core.models.implemented_issue_marker import NEEDS_TRIAGE_LABEL
from teatree.label_match import normalize_labels
from teatree.types import RawAPIDict


def admitting_label_changes(*, add: Sequence[str], remove: Sequence[str]) -> list[str]:
    """The label changes that start an issue with no card, or lift its triage hold, without a person."""
    return [
        *(f"add {label!r}" for label in sorted(_separate_labels(add) & _standing_start_labels())),
        *(f"remove {label!r}" for label in sorted(_separate_labels(remove) & {NEEDS_TRIAGE_LABEL})),
    ]


def _overlay_scopes() -> list[str]:
    return ["", *overlay_loader.get_all_overlays()]


def _standing_start_labels() -> frozenset[str]:
    return normalize_labels([standing_start_label(overlay) for overlay in _overlay_scopes()])


def refuse_admitting_labels(*, where: str, add: Sequence[str], remove: Sequence[str] = ()) -> None:
    """Refuse the label changes that decide whether the factory takes, or starts, an issue: a person's alone."""
    if refused := admitting_label_changes(add=add, remove=remove):
        msg = (
            f"refusing to {' and '.join(refused)} on {where}: that label decides whether the factory "
            "takes the issue or starts it without a card, so only a person changes it"
        )
        raise ValueError(msg)


def refuse_standing_start_labels(*, where: str, add: Sequence[str]) -> None:
    """Refuse a new issue the label an admin's standing yes rides on: it starts the issue without its card."""
    if started := sorted(_separate_labels(add) & _standing_start_labels()):
        msg = (
            f"refusing to add {', '.join(map(repr, started))} on {where}: that label decides whether the factory "
            "starts the issue without a card, so only an admin adds it"
        )
        raise ValueError(msg)


def _separate_labels(labels: Sequence[str]) -> frozenset[str]:
    """GitLab reads a comma inside one label string as a separator, so each piece is its own label."""
    return normalize_labels([piece for label in labels for piece in label.split(",")])


class IntakeVerdict(StrEnum):
    """Which rule of the decision table matched, and hence what the factory does."""

    IGNORE_NEEDS_TRIAGE = "ignore_needs_triage"
    IGNORE_EXCLUDED_LABEL = "ignore_excluded_label"
    IGNORE_UMBRELLA = "ignore_umbrella"
    IGNORE_WORK_EXISTS = "ignore_work_exists"
    IGNORE_NOT_ASSIGNED = "ignore_not_assigned"
    ACT_ASSIGNED = "act_assigned"

    @property
    def acts(self) -> bool:
        return self is IntakeVerdict.ACT_ASSIGNED


def assigned_alone_to(issue: RawAPIDict, identities: Collection[str]) -> bool:
    """Whether the issue has an assignee and every assignee is one of *identities*, compared case-folded."""
    handles = assignee_handles(issue)
    ours = {identity.casefold() for identity in identities}
    return bool(handles) and all(handle.casefold() in ours for handle in handles)


def assignee_handles(issue: RawAPIDict) -> list[str]:
    """The assignee logins of a forge issue payload; an assignee whose login cannot be read is ``""``."""
    entries = issue.get("assignees")
    if not isinstance(entries, list):
        entries = [issue["assignee"]] if issue.get("assignee") else []
    return [login_of(entry) for entry in entries]


@dataclass(frozen=True, slots=True)
class IntakeFacts:
    labels: frozenset[str]
    work_exists: bool
    assigned_to_factory: bool
    #: Why the row reads as an umbrella parent, or ``""`` when it does not — the reason
    #: travels with the fact so the decline can say which signal fired (:mod:`.umbrella`).
    umbrella_reason: str = ""


@dataclass(frozen=True, slots=True)
class IntakeLabelPolicy:
    """The overlay's two configured label SETS — the operator half of the label rules.

    One value rather than two parallel arguments, because they are read off one overlay
    config together and a caller that passes one and forgets the other silently loses a
    whole rule. Distinct from :class:`~teatree.core.intake.label_admission.LabelPolicy`,
    which is the GitLab sync path's allowlist/denylist pair.
    """

    exclude: frozenset[str] = frozenset()
    umbrella: frozenset[str] = frozenset()


#: The "nothing configured" policy: excludes nobody, and leaves the umbrella LABEL signal
#: off while the structural one still decides. A caller that omits the policy gets this.
NO_LABEL_POLICY = IntakeLabelPolicy()


def decide_intake(facts: IntakeFacts, *, exclude_labels: frozenset[str] = frozenset()) -> IntakeVerdict:
    """Apply the decision table to *facts*, top-down, first match wins.

    The table is a literal ordered sequence rather than a chain of early returns, so the
    ORDER — the thing every rule's precedence argument is about — is one readable list.
    """
    table = (
        (NEEDS_TRIAGE_LABEL in facts.labels, IntakeVerdict.IGNORE_NEEDS_TRIAGE),
        (excluded(facts.labels, exclude_labels), IntakeVerdict.IGNORE_EXCLUDED_LABEL),
        (bool(facts.umbrella_reason), IntakeVerdict.IGNORE_UMBRELLA),
        (facts.work_exists, IntakeVerdict.IGNORE_WORK_EXISTS),
        (not facts.assigned_to_factory, IntakeVerdict.IGNORE_NOT_ASSIGNED),
    )
    return next((verdict for matched, verdict in table if matched), IntakeVerdict.ACT_ASSIGNED)


@dataclass(frozen=True, slots=True)
class SuppliedFacts:
    """The facts only the caller can establish; everything else is read off the payload."""

    work_exists: bool
    assigned_to_factory: bool


def decide_issue_intake(
    issue: RawAPIDict,
    *,
    supplied: SuppliedFacts,
    label_policy: IntakeLabelPolicy = NO_LABEL_POLICY,
) -> IntakeVerdict:
    """:func:`decide_intake` against a raw forge issue payload.

    An empty ``label_policy.umbrella`` means no marker labels are configured, not "use
    the shipped set" — the structural signal still decides on the body alone.
    """
    labels = payload_labels(issue)
    return decide_intake(
        IntakeFacts(
            labels=labels,
            work_exists=supplied.work_exists,
            assigned_to_factory=supplied.assigned_to_factory,
            umbrella_reason=umbrella_reason(
                body=body_of(issue),
                labels=labels,
                umbrella_labels=label_policy.umbrella,
            ),
        ),
        exclude_labels=label_policy.exclude,
    )


def resolve_umbrella_labels(overlay: str) -> frozenset[str]:
    """The effective umbrella-marker labels for *overlay* — ``umbrella_issue_labels``.

    An explicitly emptied list resolves to the empty set rather than the shipped default:
    the operator turned the label signal off, and the structural signal still stands.
    """
    return normalize_labels(get_effective_settings(overlay or None).umbrella_issue_labels)
