from typing import TYPE_CHECKING, ClassVar, NotRequired, TypedDict

from django.db import models, transaction
from django.utils import timezone

from teatree.core.models.finding_standard import Finding, is_blocking
from teatree.core.models.reviewer_identity import normalize_reviewer_identity

if TYPE_CHECKING:
    from teatree.core.models.review_verdict import ReviewVerdict

#: A counter-reproduction is a content floor, not proof of execution: a command or test node id too
#: short to be run, or an observed result too short to say anything, never answers a reproduced failure.
MIN_COUNTER_COMMAND_CHARS = 8
MIN_COUNTER_RESULT_CHARS = 16

HOLD_CLASSIFICATIONS = frozenset({"venue_limit", "disproved_premise"})
STANDING_HOLD_UNANSWERED_PREFIX = "merge-safe review leaves standing HOLD verdicts unanswered: "
HOLD_DISPOSITIONS_SHAPE = (
    "review_verdict.hold_dispositions: [{hold_id, points: [{index, classification: "
    "disproved_premise|venue_limit, citation, counter_reproduction: {command, observed_result}}]}]"
)


class CounterReproduction(TypedDict):
    command: str
    observed_result: str


class HoldPointResponse(TypedDict):
    index: int
    classification: str
    citation: str
    counter_reproduction: NotRequired[CounterReproduction]


class ReviewHoldDispositionError(ValueError):
    pass


class StandingHoldUnansweredError(ReviewHoldDispositionError):
    def __init__(self, hold_ids: list[int]) -> None:
        super().__init__(
            f"{STANDING_HOLD_UNANSWERED_PREFIX}{hold_ids}. A merge_safe verdict answers "
            f"every blocking point of each in {HOLD_DISPOSITIONS_SHAPE}; when a point still stands, return hold"
        )
        self.hold_ids = hold_ids


def _check_pair(hold: "ReviewVerdict", clearing_verdict: "ReviewVerdict") -> None:
    if hold.verdict != "hold" or clearing_verdict.verdict != "merge_safe":
        msg = "a hold requires a later merge-safe verdict"
        raise ReviewHoldDispositionError(msg)
    if (
        hold.slug.casefold() != clearing_verdict.slug.casefold()
        or hold.pr_id != clearing_verdict.pr_id
        or hold.reviewed_sha != clearing_verdict.reviewed_sha
    ):
        msg = "the clearing verdict must cover the same PR and head"
        raise ReviewHoldDispositionError(msg)
    if clearing_verdict.pk <= hold.pk or normalize_reviewer_identity(
        clearing_verdict.reviewer_identity
    ) == normalize_reviewer_identity(hold.reviewer_identity):
        msg = "a later independent reviewer must answer the hold"
        raise ReviewHoldDispositionError(msg)
    if hold.gh_verify_result == "failed":
        msg = "a confirmed failed check cannot be dispositioned"
        raise ReviewHoldDispositionError(msg)


def _squashed(text: object) -> str:
    return " ".join(str(text or "").split()).casefold()


def _counter_reproduction_error(point: HoldPointResponse, finding: Finding) -> str:
    counter = point.get("counter_reproduction")
    if not isinstance(counter, dict):
        return "a point whose finding carries an executed reproduction needs a counter_reproduction"
    command, result = _squashed(counter.get("command")), _squashed(counter.get("observed_result"))
    if len(command) < MIN_COUNTER_COMMAND_CHARS or len(result) < MIN_COUNTER_RESULT_CHARS:
        return "counter_reproduction needs the command that was run and the result it printed"
    if command == result or _squashed(finding.reproduction) in {command, result}:
        return "counter_reproduction must be a run of its own, not the held reproduction repeated"
    return ""


def _check_points(hold: "ReviewVerdict", points: list[HoldPointResponse]) -> None:
    required = ReviewHoldDisposition.blocking_indices(hold)
    answered = [point.get("index") for point in points]
    if len(set(answered)) != len(answered) or set(answered) != required:
        msg = f"every held point requires a response; unanswered: {sorted(required - set(answered))}"
        raise ReviewHoldDispositionError(msg)
    for point in points:
        if point.get("classification") not in HOLD_CLASSIFICATIONS or not str(point.get("citation", "")).strip():
            msg = "each response requires a classification and citation"
            raise ReviewHoldDispositionError(msg)
        if point["classification"] == "venue_limit" and (
            point["index"] < 0 or hold.structured_findings[point["index"]].basis != "venue_limit"
        ):
            msg = "venue_limit can answer only a venue-limit finding"
            raise ReviewHoldDispositionError(msg)
        if point["index"] >= 0:
            finding = hold.structured_findings[point["index"]]
            if ReviewHoldDisposition.needs_counter_reproduction(finding) and (
                error := _counter_reproduction_error(point, finding)
            ):
                raise ReviewHoldDispositionError(error)


class ReviewHoldDisposition(models.Model):
    hold = models.ForeignKey("core.ReviewVerdict", on_delete=models.CASCADE, related_name="hold_dispositions")
    if TYPE_CHECKING:
        hold_id: int

    clearing_verdict = models.ForeignKey("core.ReviewVerdict", on_delete=models.CASCADE, related_name="cleared_holds")
    points = models.JSONField(default=list)
    recorded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_review_hold_disposition"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["hold", "clearing_verdict"], name="uniq_review_hold_disposition_pair")
        ]

    def __str__(self) -> str:
        return f"review-hold-disposition<{self.pk}>"

    @classmethod
    def record(
        cls, *, hold: "ReviewVerdict", clearing_verdict: "ReviewVerdict", points: list[HoldPointResponse]
    ) -> "ReviewHoldDisposition":
        """Record the answers to every blocking point of *hold*, or refuse."""
        _check_pair(hold, clearing_verdict)
        _check_points(hold, points)
        return cls._stored(hold, clearing_verdict, points)

    @classmethod
    def _stored(
        cls, hold: "ReviewVerdict", clearing_verdict: "ReviewVerdict", points: list[HoldPointResponse]
    ) -> "ReviewHoldDisposition":
        with transaction.atomic():
            row, created = cls.objects.get_or_create(
                hold=hold, clearing_verdict=clearing_verdict, defaults={"points": points}
            )
            if not created and row.points != points:
                msg = "a recorded disposition is immutable"
                raise ReviewHoldDispositionError(msg)
            return row

    @staticmethod
    def needs_counter_reproduction(finding: Finding) -> bool:
        return is_blocking(finding) and (bool(finding.reproduction.strip()) or finding.basis == "executed")

    @staticmethod
    def blocking_indices(hold: "ReviewVerdict") -> set[int]:
        indices = {index for index, finding in enumerate(hold.structured_findings) if is_blocking(finding)}
        return indices or {-1}

    def answered_indices(self) -> set[int]:
        return {point["index"] for point in self.points}

    def covers(self, hold: "ReviewVerdict") -> bool:
        return self.answered_indices() == self.blocking_indices(hold)

    def carry_forward(self, *, hold: "ReviewVerdict", clearing_verdict: "ReviewVerdict") -> "ReviewHoldDisposition":
        _check_pair(self.hold, self.clearing_verdict)
        _check_points(self.hold, self.points)
        if (
            hold.reviewed_sha != clearing_verdict.reviewed_sha
            or hold.reviewer_identity_normalized != self.hold.reviewer_identity_normalized
            or clearing_verdict.reviewer_identity_normalized != self.clearing_verdict.reviewer_identity_normalized
        ):
            msg = "carried disposition must preserve its reviewer identities at one head"
            raise ReviewHoldDispositionError(msg)
        row, created = type(self).objects.get_or_create(
            hold=hold, clearing_verdict=clearing_verdict, defaults={"points": self.points}
        )
        if not created and row.points != self.points:
            msg = "a carried disposition is immutable"
            raise ReviewHoldDispositionError(msg)
        return row


def standing_hold_remedy(holds: list["ReviewVerdict"]) -> str:
    """The refusal for standing *holds*: what each leaves unanswered."""
    parts = []
    for hold in holds:
        answered = {
            index for row in ReviewHoldDisposition.objects.filter(hold=hold) for index in row.answered_indices()
        }
        parts.append(f"#{hold.pk} unanswered {sorted(ReviewHoldDisposition.blocking_indices(hold) - answered)}")
    return (
        f"standing HOLD verdict(s) {', '.join(parts)}; push a fix and get the new head reviewed "
        "or record an independent cited disposition"
    )
