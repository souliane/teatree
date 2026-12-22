"""Per-ticket review-evidence artifact gating review-request and cross-repo close.

Two artifact kinds share one append-only table:

* ``COLD_REVIEW`` — the review-evidence artifact the review-request broadcast
    is gated on. A broadcast is refused unless the ticket is ``SELF_REVIEWED`` *and*
    a cold-review evidence row exists (reviewer identity, verdict, head SHA,
    timestamp). The gate also accepts an existing
    :class:`~teatree.core.models.review_verdict.ReviewVerdict` as equivalent
    evidence, so the normal cold-review step — which already records a
    ``ReviewVerdict`` — satisfies the gate with no change to that path.
* ``INTEGRATION_REVIEW`` — the second artifact kind: an integration review of
    the *combined* changeset when a ticket touches ≥ 2 repos. Ticket close
    (``mark_delivered``) is gated on an integration-review row whose ``repos``
    cover the ticket's repos.

Mirrors the ``MergeClear`` / ``ReviewVerdict`` / ``PlanArtifact`` shape: a
dedicated durable row alongside ``Ticket``, an append-only guarded factory
(:meth:`record`) that validates before any row is written, and the same
maker≠checker + full-SHA primitives from ``merge_clear`` so a self-attested or
tree-unbound artifact can never advance a gate.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity, project_repo_identity_for_ticket
from teatree.core.models.merge_clear import SHA_FULL_LEN, is_commit_sha
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity, unrecognised_reviewer_message
from teatree.core.models.ticket import Ticket

_MIN_INTEGRATION_REPOS = 2


class ReviewEvidenceError(ValueError):
    """A ``ReviewEvidence`` row was rejected at record time — the contract failed."""


class ReviewEvidenceManager(models.Manager["ReviewEvidence"]):
    """Read surface for the two review-gate lookups."""

    def for_ticket(self, ticket: "Ticket", kind: str = "") -> "models.QuerySet[ReviewEvidence]":
        qs = self.filter(ticket=ticket)
        return qs.filter(kind=kind) if kind else qs

    def has_cold_review(self, ticket: "Ticket") -> bool:
        """Whether a cold-review evidence row exists for the ticket."""
        return self.for_ticket(ticket, ReviewEvidence.Kind.COLD_REVIEW).exists()

    def cold_review_at(self, ticket: "Ticket", *, repo: str, head: str) -> "ReviewEvidence | None":
        if not repo.strip() or not head.strip():
            return None
        identity = project_repo_identity_for_ticket(ticket)
        at_head = self.for_ticket(ticket, ReviewEvidence.Kind.COLD_REVIEW).filter(head_sha=head.strip().lower())
        return next(
            (row for row in at_head.order_by("-recorded_at", "-pk") if identity.covers([repo], row.repos)),
            None,
        )

    def has_integration_review_covering(
        self, ticket: "Ticket", repos: list[str], *, current_heads: Mapping[str, str]
    ) -> bool:
        """Whether the ticket's newest integration review passed, covers every repo in *repos*, and saw its head.

        The newest row governs, so a later hold or an unknown verdict leaves the combined changeset unreviewed, and
        each repo's current head (*current_heads*, by repo) must be the head the review saw: one that cannot be read
        is not. An empty *repos* is trivially covered (no cross-repo obligation).
        """
        if not ProjectRepoIdentity({}).distinct(repos):
            return True
        latest = self.for_ticket(ticket, ReviewEvidence.Kind.INTEGRATION_REVIEW).order_by("-recorded_at", "-pk").first()
        if latest is None or not latest.passes():
            return False
        identity = project_repo_identity_for_ticket(ticket)
        if not identity.covers(repos, latest.repos):
            return False
        seen = identity.heads(latest.reviewed_heads if isinstance(latest.reviewed_heads, dict) else {})
        current = identity.heads(current_heads)
        return all(
            (head := seen.get(identity.canonical(repo))) and current.get(identity.canonical(repo)) == head
            for repo in identity.distinct(repos)
        )


class ReviewEvidence(models.Model):
    """One recorded review-evidence artifact for a ticket (cold or integration).

    Append-only: a fresh review records a new row, so the latest governs and
    the history is an immutable audit trail. ``repos`` records the changeset
    the review covered — a single repo for a cold review, the ≥ 2 combined
    repos for an integration review.
    """

    class Kind(models.TextChoices):
        COLD_REVIEW = "cold_review", "Cold review"
        INTEGRATION_REVIEW = "integration_review", "Integration review"

    #: Free-text ``verdict`` spellings that REFUSE the changeset, mirroring
    #: ``ReviewVerdict.Verdict.HOLD``. A gate treats a row carrying one as
    #: recorded evidence that the review said no, never as coverage.
    BLOCKING_VERDICTS: ClassVar[frozenset[str]] = frozenset({"hold", "block", "blocked", "reject", "rejected"})
    #: The spellings that PASS it: only these count as coverage, so an unknown word is never read as a pass.
    PASSING_VERDICTS: ClassVar[frozenset[str]] = frozenset({"pass", "passed", "merge_safe", "approved"})

    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name="review_evidences",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    reviewer_identity = models.CharField(max_length=255)
    verdict = models.CharField(max_length=32)
    head_sha = models.CharField(max_length=64)
    repos = models.JSONField(default=list, blank=True)
    #: An integration review's reviewed head of each repo it covers, keyed by the repo as the gate compares it.
    reviewed_heads = models.JSONField(default=dict, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)

    objects: ClassVar[ReviewEvidenceManager] = ReviewEvidenceManager()

    class Meta:
        db_table = "teatree_review_evidence"
        ordering: ClassVar = ["-recorded_at"]
        indexes: ClassVar = [models.Index(fields=["ticket", "kind", "recorded_at"])]

    if TYPE_CHECKING:
        # Django synthesises the ``<fk>_id`` shadow attribute at class-prep time —
        # invisible to a static checker. Declared here (annotation-only, never
        # evaluated at runtime) so ``__str__`` reads the id without a relation query.
        ticket_id: int

    def __str__(self) -> str:
        return f"review-evidence<ticket:{self.ticket_id} {self.kind}@{self.head_sha[:8]}>"  # type: ignore[attr-defined]

    def is_blocking(self) -> bool:
        return self.verdict.strip().lower() in self.BLOCKING_VERDICTS

    def passes(self) -> bool:
        return self.verdict.strip().lower() in self.PASSING_VERDICTS

    @classmethod
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def record(  # noqa: PLR0913 — the artifact field set IS the public record contract, same rationale as ReviewVerdict.record.
        cls,
        *,
        ticket: "Ticket",
        kind: str,
        reviewer_identity: str,
        verdict: str,
        head_sha: str,
        repos: list[str] | None = None,
        reviewed_heads: Mapping[str, str] | None = None,
    ) -> "ReviewEvidence":
        """The single guarded factory for a review-evidence row.

        Validates before any row is written and raises
        :class:`ReviewEvidenceError` on the first violation: a known ``kind``;
        a non-empty ``verdict``; a non-empty ``reviewer_identity`` that is not a
        maker/coding-agent/loop role (an evidence row records an *independent*
        review, never a self-attestation — the same §17.8 clause-3 invariant
        ``ReviewVerdict.record`` enforces); a full 40-char hex ``head_sha`` (so
        the artifact binds to an exact tree). An ``INTEGRATION_REVIEW`` must
        cover ≥ 2 distinct repos — a single-repo "integration" review is
        vacuous, and it names the full reviewed head of each repo it covers. Construction is atomic so a rejected
        artifact leaves no row.
        """
        normalized_kind = kind.strip().lower()
        valid_kinds = {choice.value for choice in cls.Kind}
        if normalized_kind not in valid_kinds:
            msg = f"Unknown kind {kind!r}; valid: {sorted(valid_kinds)}"
            raise ReviewEvidenceError(msg)

        cleaned_verdict = verdict.strip()
        if not cleaned_verdict:
            msg = "verdict is required and must be non-empty"
            raise ReviewEvidenceError(msg)

        reviewer = reviewer_identity.strip()
        if not reviewer:
            msg = "reviewer_identity is required and must be non-empty"
            raise ReviewEvidenceError(msg)
        if not is_independent_reviewer_identity(reviewer):
            raise ReviewEvidenceError(
                unrecognised_reviewer_message(reviewer, subject="a review-evidence artifact", verb="recorded")
            )

        if not is_commit_sha(head_sha):
            candidate = head_sha.strip()
            msg = (
                f"head_sha {head_sha!r} (length={len(candidate)}) is not a full {SHA_FULL_LEN}-char hex "
                f"commit SHA — a review-evidence artifact binds to the exact reviewed tree. Pass the full "
                f"40-char SHA (e.g. `git rev-parse HEAD`)"
            )
            raise ReviewEvidenceError(msg)

        normalized_repos = ProjectRepoIdentity({}).distinct(repos)
        if normalized_kind == cls.Kind.INTEGRATION_REVIEW and len(normalized_repos) >= _MIN_INTEGRATION_REPOS:
            normalized_repos = project_repo_identity_for_ticket(ticket).distinct(normalized_repos)
        if normalized_kind == cls.Kind.INTEGRATION_REVIEW and len(normalized_repos) < _MIN_INTEGRATION_REPOS:
            msg = (
                f"an integration review must cover ≥ {_MIN_INTEGRATION_REPOS} distinct repos (got "
                f"{normalized_repos}) — it certifies the COMBINED cross-repo changeset"
            )
            raise ReviewEvidenceError(msg)
        heads = (
            cls._integration_heads(ticket, normalized_repos, reviewed_heads)
            if normalized_kind == cls.Kind.INTEGRATION_REVIEW
            else {}
        )

        with transaction.atomic():
            return cls.objects.create(
                ticket=ticket,
                kind=normalized_kind,
                reviewer_identity=reviewer,
                verdict=cleaned_verdict,
                head_sha=head_sha.strip().lower(),
                repos=normalized_repos,
                reviewed_heads=heads,
            )

    @staticmethod
    def _integration_heads(
        ticket: "Ticket", repos: list[str], reviewed_heads: Mapping[str, str] | None
    ) -> dict[str, str]:
        identity = project_repo_identity_for_ticket(ticket)
        heads = identity.heads(reviewed_heads or {})
        required = dict.fromkeys(identity.canonical(repo) for repo in repos)
        if unbound := [repo for repo in required if not is_commit_sha(heads.get(repo, ""))]:
            msg = (
                "an integration review binds the full reviewed head of each repo it covers; "
                f"none for {', '.join(unbound)}"
            )
            raise ReviewEvidenceError(msg)
        return {repo: heads[repo] for repo in required}
