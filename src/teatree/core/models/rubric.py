"""Per-ticket rubric of checkable acceptance criteria graded by an independent verifier.

Encodes the standing rule "declare done only on a verified, full-spec outcome" as a
durable, mechanical record. Each ticket carries a :class:`Rubric` of N
:class:`RubricCriterion` rows; an independent verifier (the grader, ``!= maker``)
records a per-criterion PASS/FAIL bound to the reviewed tree's SHA. The rubric is
"satisfied" only when EVERY criterion is PASS by a non-maker grader at the current head
— :meth:`Rubric.is_fully_passed_at`. A verifier grading a checklist beats self-critique.

The record follows the durable, compaction-surviving pattern of
:class:`teatree.core.models.review_verdict.ReviewVerdict` / ``MergeClear``: the DB
row is the truth, and the guarded :meth:`RubricCriterion.record_grade` factory shares
``MergeClear``'s validation primitives (``is_commit_sha``, ``is_independent_reviewer_identity``) so
the rubric grade contract and the CLEAR/verdict contract cannot drift apart.

The plan is the PRIMARY producer: ``PlanArtifact.record`` derives its manifest's ``acceptance_criteria``
into rows (``rubric_replan``, on :meth:`Rubric.add_criteria`). ``ticket rubric-set`` is the operator seam
alongside it, taking explicit criteria. The LLM grader lives in :mod:`teatree.eval.judge`
(``JudgeSpec.rubric`` + ``ClaudeJudge.grade``, the in-process Agent SDK); it is kept SEPARATE here on
purpose — extracting a shared grader would couple the metered-LLM path to this DB-record path.
"""

from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from importlib import import_module
from typing import TYPE_CHECKING, ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.models.merge_clear import SHA_FULL_LEN, is_commit_sha
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity, unrecognised_reviewer_message
from teatree.core.models.rubric_delivery import delivery_at, repository_key
from teatree.core.models.rubric_grade import RubricError, normalize_grades
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.models.ticket import Ticket
from teatree.core.models.waiting_item import WaitingItem
from teatree.quality.falsifiable_criteria import falsifiability_violation

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet

    from teatree.core.models.rubric_grading_rules import GradingScope
    from teatree.core.models.types import RubricGrade


def criterion_text_hash(text: str) -> str:
    return sha256(text.strip().encode("utf-8")).hexdigest()[:32]


class RubricManager(models.Manager["Rubric"]):
    """Read surface for the per-ticket rubric lookup (the done-gate + the CLI)."""

    def active_for_ticket(self, ticket: Ticket) -> "Rubric | None":
        """The ticket's active (most-recently-created) rubric, or ``None``.

        ``populate`` is a get-or-create so a ticket has at most one rubric; ordering
        by ``-created_at`` and taking the first is the active row.
        """
        return self.filter(ticket=ticket).order_by("-created_at").first()


class Rubric(models.Model):
    """The per-ticket acceptance-criteria checklist an independent verifier grades.

    One active rubric per ticket: :meth:`populate` is a get-or-create that replaces
    the criteria atomically, so re-running ``rubric-set`` re-states the checklist
    rather than stacking duplicates. The done-gate (:func:`teatree.core.gates.
    rubric_gate.check_rubric_satisfied`) reads :meth:`is_fully_passed_at` against the
    PR's live head SHA; an empty / ungraded / failed / uncited / stale-SHA / maker-graded
    rubric is NOT fully passed — the gate fails CLOSED.
    """

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="rubrics")
    created_at = models.DateTimeField(default=timezone.now)

    objects: ClassVar[RubricManager] = RubricManager()

    if TYPE_CHECKING:
        ticket_id: int

    class Meta:
        db_table = "teatree_rubric"
        ordering: ClassVar = ["-created_at"]
        indexes: ClassVar = [models.Index(fields=["ticket", "-created_at"])]

    def __str__(self) -> str:
        return f"rubric<ticket={self.ticket_id} criteria={self.criteria.count()}>"

    @property
    def criteria(self) -> "QuerySet[RubricCriterion]":
        """The rubric's criteria, ordered by ``ordinal`` (the explicit reverse accessor).

        An explicit ``objects.filter`` property (the ``eval_run.EvalRunRecord.results``
        pattern) so the type checker resolves the reverse relation, rather than relying
        on the implicit Django related-manager.
        """
        return RubricCriterion.objects.filter(rubric=self).order_by("ordinal")

    @classmethod
    def populate(cls, ticket: Ticket, criteria: list[str]) -> "Rubric":
        """Get-or-create the ticket's rubric and replace its criteria, all PENDING.

        ``criteria`` is the explicit list of acceptance-criterion texts (the
        ``rubric-set`` seam — no ``/plan`` derivation). An empty list is refused: a
        rubric with no criteria would pass the gate vacuously (``is_fully_passed_at``
        already fails closed on it, but refusing here surfaces the mistake at
        population time). Replacing the criteria resets every grade to PENDING, so a
        re-stated rubric must be re-graded — a stale PASS can never carry over to a
        changed checklist.

        A checklist whose criteria are ALL satisfiable by inaction ("X stays unchanged",
        "the suite passes unmodified") is refused for the same reason emptiness is: no
        state of the world makes it FAIL, so a correct verifier grading it PASS
        certifies nothing.
        """
        cleaned = list(dict.fromkeys(text.strip() for text in criteria if text.strip()))
        if not cleaned:
            msg = "a rubric needs at least one non-empty criterion — an empty rubric passes the gate vacuously"
            raise RubricError(msg)
        get_resolver(RULE_DECIDED)("acceptance_criteria", cleaned, ticket)
        violation = falsifiability_violation(cleaned)
        if violation:
            raise RubricError(violation)
        with transaction.atomic():
            rubric, _ = cls.objects.get_or_create(ticket=ticket)
            restatement = import_module("teatree.core.models.rubric_restatement")
            dropped = restatement.dropped_rows(rubric.criteria, cleaned)
            rubric.criteria.delete()
            RubricCriterion.objects.bulk_create(
                [RubricCriterion(rubric=rubric, ordinal=ordinal, text=text) for ordinal, text in enumerate(cleaned)]
            )
            ticket.merge_extra(
                set_keys={"rubric_grades_by_head": {}, "rubric_grades_recorded": False},
                append_to_lists={"rubric_dropped": [*dropped]} if dropped else None,
            )
            if dropped:
                WaitingItem.objects.add(restatement.restatement_notice(ticket, dropped))
        return rubric

    @classmethod
    def add_criteria(cls, ticket: Ticket, criteria: list[str]) -> "Rubric | None":
        """ADD *criteria* to *ticket*'s rubric, idempotent on text; ``None`` when none are given.

        Additive rather than :meth:`populate`'s replace, and that is the whole design: a
        replace resets every grade, so a ticket graded on its plan would reach coding with
        that grade silently gone, and an operator's own checklist would be overwritten.
        The plan producer builds on both properties and only then drops the rows a later
        plan no longer states (``rubric_replan``).

        The checklist is still refused when every criterion is satisfiable by inaction
        (:func:`~teatree.quality.falsifiable_criteria.falsifiability_violation`), judged
        on the criteria being ADDED: an unfalsifiable set certifies nothing whether it
        arrives through the operator seam or the plan.

        A text the ticket's owner waived (``rubric_waivers``) or the test-only rule withheld
        (``rubric_withheld``) is skipped, so a later seed never re-adds it.
        """
        cleaned = [text.strip() for text in criteria if text.strip()]
        if not cleaned:
            return None
        violation = falsifiability_violation(cleaned)
        if violation:
            raise RubricError(violation)
        with transaction.atomic():
            rubric, _ = cls.objects.get_or_create(ticket=ticket)
            existing = set(rubric.criteria.values_list("text", flat=True))
            extra = Ticket.objects.get(pk=ticket.pk).extra or {}
            waivers = [entry for entry in extra.get("rubric_waivers") or [] if isinstance(entry, dict)]
            withheld = extra.get("rubric_withheld") or []
            waived = {entry.get("text_hash") for entry in [*waivers, *withheld] if isinstance(entry, dict)}
            spent = [*rubric.criteria.values_list("ordinal", flat=True)]
            spent += [entry["ordinal"] for entry in waivers if isinstance(entry.get("ordinal"), int)]
            ordinal = max(spent, default=-1) + 1
            for text in cleaned:
                if text in existing or criterion_text_hash(text) in waived:
                    continue
                RubricCriterion.objects.create(rubric=rubric, ordinal=ordinal, text=text)
                existing.add(text)
                ordinal += 1
        return rubric

    @classmethod
    def seed_phase_criterion(cls, ticket: Ticket, phase: str) -> "Rubric | None":
        """ADD *phase*'s standing criterion; ``None`` when it has none."""
        text = PHASE_CRITERIA.get(phase)
        if text is None:
            return None
        rubric = cls.add_criteria(ticket, [text])
        import_module("teatree.core.models.rubric_test_only").apply_on_seed(ticket, text)
        return rubric

    @staticmethod
    def carry_grades(ticket: Ticket, *, from_head: str, to_head: str, only: set[str] | None = None) -> int:
        """Re-record the grades bound to *from_head* at *to_head*, keeping every grader and rationale.

        A criterion already graded at *to_head* keeps its own grade; the count is the grades added.
        Each copy names the head its grade was measured at, so it never reads as a second measurement.
        """
        by_head = (Ticket.objects.get(pk=ticket.pk).extra or {}).get("rubric_grades_by_head")
        if not isinstance(by_head, dict):
            return 0
        source, target = from_head.strip().lower(), to_head.strip().lower()
        carried = by_head.get(source)
        at_target = by_head.get(target) or {}
        if not isinstance(carried, dict) or not isinstance(at_target, dict):
            return 0
        added = {
            key: {"measured_at": source, **grade}
            for key, grade in carried.items()
            if key not in at_target and (only is None or key in only)
        }
        if added:
            ticket.merge_extra(merge_into_dicts={"rubric_grades_by_head": {target: {**at_target, **added}}})
        return len(added)

    normalize_grades = staticmethod(normalize_grades)

    def grading_scope(self, *, planning_rows: frozenset[int] = frozenset()) -> "GradingScope":
        """The criteria as plain data, so grades are checked before anything is stamped and without a query."""
        from teatree.core.models.rubric_grading_rules import GradingScope

        hashes = {criterion.ordinal: criterion.text_hash for criterion in self.criteria}
        return GradingScope(
            rubric_pk=self.pk, ticket_pk=self.ticket_id, text_hashes=hashes, planning_rows=planning_rows
        )

    def apply_grades(
        self,
        grades: "list[RubricGrade]",
        *,
        grader_identity: str,
        reviewed_sha: str,
        require_text_hash: bool = False,
    ) -> int:
        """Stamp every grade through the guarded factory, all-or-nothing; return the count.

        ONE atomic, so a refusal on the last grade un-stamps the first: a half-graded
        rubric is never recorded.

        An unknown ordinal and an invalid grade (uncited PASS / maker grader / bad SHA)
        both raise :class:`RubricError` — one refusal type, so a caller that must
        translate a refusal into an envelope error catches once.
        """
        graded = 0
        scope = self.grading_scope()
        with transaction.atomic():
            for grade in grades:
                if refusal := scope.grade_refusal(grade, require_text_hash=require_text_hash):
                    raise RubricError(refusal)
                criterion = self.criteria.get(ordinal=grade["ordinal"])
                criterion.record_grade(
                    status=str(grade["status"]),
                    grader_identity=grader_identity,
                    reviewed_sha=reviewed_sha,
                    rationale=str(grade.get("rationale", "")),
                    evidence=grade,
                )
                graded += 1
        return graded

    def unverified_reason(self, head_sha: str | None = None, *, waived: bool = False) -> str:
        """The first reason this rubric is not fully verified, or ``""``.

        The ONE ladder both consumers walk — the delivered-time gate passes no
        *head_sha* (a delivered ticket's head has long since moved past the reviewed
        one), the merge gate passes the live head so the stale rung applies. Each rung
        NAMES the criteria that failed it, so the remediation points at what to fix
        rather than at a count.

        *waived* applies to a human-authorized plan bypass or an owner-merged
        delivery; it keeps exactly one rung, a recorded FAIL.
        """
        criteria = list(self.criteria.all())
        if head_sha is not None and not waived:
            selected = self.criteria_at_head(criteria, head_sha)
            if selected is None:
                extra = Ticket.objects.get(pk=self.ticket.pk).extra or {}
                by_head = extra.get("rubric_grades_by_head") or {}
                if isinstance(by_head, dict) and by_head:
                    return (
                        f"rubric grades are stale: none recorded for current head {head_sha[:8]} — {_named(criteria)}"
                    )
                return f"rubric has no grades recorded for current head {head_sha[:8]} — {_named(criteria)}"
            criteria = selected
        if not waived and not criteria:
            return "the rubric has no criteria recorded"
        for rung in _CRITERION_RUNGS:
            if waived and rung is not _FAIL_RUNG:
                continue
            offending = [c for c in criteria if rung.matches(c)]
            if offending:
                return rung.message(offending, len(criteria))
        if head_sha is None or waived:
            return ""
        return _stale_reason(criteria, head_sha)

    def criteria_at_head(self, criteria: "list[RubricCriterion]", head_sha: str) -> "list[RubricCriterion] | None":
        extra = Ticket.objects.get(pk=self.ticket.pk).extra or {}
        if not extra.get("rubric_grades_recorded"):
            return criteria
        by_head = extra.get("rubric_grades_by_head") or {}
        grades = by_head.get(head_sha.strip().lower()) if isinstance(by_head, dict) else None
        if not isinstance(grades, dict):
            return None
        selected = []
        for criterion in criteria:
            view = copy(criterion)
            grade = grades.get(str(criterion.pk))
            if isinstance(grade, dict):
                view.status = grade.get("status", RubricCriterion.Status.PENDING)
                view.grader_identity = grade.get("grader_identity", "")
                view.reviewed_sha = head_sha.strip().lower()
                view.rationale = grade.get("rationale", "")
            else:
                view.status = RubricCriterion.Status.PENDING
            selected.append(view)
        return selected

    def is_fully_passed_at(self, head_sha: str) -> bool:
        """True iff EVERY criterion is a cited PASS by an independent grader at ``head_sha``."""
        return not self.unverified_reason(head_sha)


class RubricCriterion(models.Model):
    """One checkable acceptance criterion plus its independent-verifier grade.

    The grade is recorded ONLY through the guarded :meth:`record_grade` factory,
    which enforces (mirroring ``ReviewVerdict.record``): a full 40-char hex
    ``reviewed_sha`` (so the head-bind compare cannot silently fail), a non-empty
    ``grader_identity`` that is NOT a maker/coding-agent/loop role (the maker can
    never self-attest a criterion — ``is_independent_reviewer_identity``), and a terminal
    ``pass``/``fail`` status, and — for a PASS — a non-empty ``rationale`` citing what
    proves it. An ungraded criterion stays PENDING and fails the done-gate closed.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PASS = "pass", "Pass"
        FAIL = "fail", "Fail"

    rubric = models.ForeignKey(Rubric, on_delete=models.CASCADE, related_name="criteria_set")
    ordinal = models.IntegerField()
    text = models.TextField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    grader_identity = models.CharField(max_length=255, default="")
    reviewed_sha = models.CharField(max_length=64, default="")
    rationale = models.TextField(default="", blank=True)
    delivery = models.JSONField(default=dict, blank=True)
    graded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "teatree_rubric_criterion"
        ordering: ClassVar = ["rubric", "ordinal"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["rubric", "ordinal"], name="uniq_rubric_criterion_ordinal"),
        ]

    def __str__(self) -> str:
        return f"criterion<rubric={self.rubric_id} #{self.ordinal} {self.status}>"  # ty: ignore[unresolved-attribute]

    @property
    def text_hash(self) -> str:
        return criterion_text_hash(self.text)

    def record_grade(
        self,
        *,
        status: str,
        grader_identity: str,
        reviewed_sha: str,
        rationale: str = "",
        evidence: "RubricGrade | None" = None,
    ) -> None:
        """The single guarded factory for a criterion grade — validate, then stamp.

        Raises :class:`RubricError` with a precise reason on the first violation: a
        terminal ``pass``/``fail`` ``status`` (PENDING is not a grade); a non-empty
        ``grader_identity`` that is not a maker/coding-agent/loop role (the same
        ``is_independent_reviewer_identity`` guard ``MergeClear.issue`` / ``ReviewVerdict.record``
        use — the grader is an INDEPENDENT verifier); a full 40-char hex
        ``reviewed_sha`` (the same bind-to-the-exact-tree rule, so the done-gate's
        head-equality check cannot silently fail on a truncated SHA).
        """
        from teatree.core.models.rubric_grading_rules import grade_status_refusal

        if refusal := grade_status_refusal(status, rationale):
            raise RubricError(refusal)
        graded_status = self.Status(status.strip().lower())
        cited = rationale.strip()

        grader = grader_identity.strip()
        if not grader:
            msg = "grader_identity is required and must be non-empty"
            raise RubricError(msg)
        if not is_independent_reviewer_identity(grader):
            raise RubricError(unrecognised_reviewer_message(grader, subject="a rubric criterion", verb="graded"))

        if not is_commit_sha(reviewed_sha):
            candidate = reviewed_sha.strip()
            msg = (
                f"reviewed_sha {reviewed_sha!r} (length={len(candidate)}) is not a full {SHA_FULL_LEN}-char hex "
                f"commit SHA — a grade binds to the exact reviewed tree so the done-gate's live-head equality "
                f"check can compare it against the forge's headRefOid. Pass the full 40-char SHA (e.g. "
                f"`git rev-parse HEAD`)"
            )
            raise RubricError(msg)

        ticket = self.rubric.ticket
        with transaction.atomic():
            locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
            by_head = dict((locked.extra or {}).get("rubric_grades_by_head") or {})
            if not (locked.extra or {}).get("rubric_grades_recorded"):
                for old in self.rubric.criteria.all():
                    if old.status in {self.Status.PASS, self.Status.FAIL} and is_commit_sha(old.reviewed_sha):
                        prior = dict(by_head.get(old.reviewed_sha) or {})
                        prior[str(old.pk)] = {
                            "status": str(old.status),
                            "grader_identity": old.grader_identity,
                            "rationale": old.rationale,
                        }
                        by_head[old.reviewed_sha] = prior
            self.status = graded_status
            self.grader_identity = grader
            self.reviewed_sha = reviewed_sha.strip().lower()
            self.rationale = cited
            self.graded_at = timezone.now()
            self._update_delivery(evidence or {})
            self.save(update_fields=["status", "grader_identity", "reviewed_sha", "rationale", "graded_at", "delivery"])
            at_head = dict(by_head.get(self.reviewed_sha) or {})
            at_head[str(self.pk)] = {
                "status": graded_status.value,
                "grader_identity": self.grader_identity,
                "rationale": self.rationale,
            }
            by_head[self.reviewed_sha] = at_head
            ticket.merge_extra(set_keys={"rubric_grades_by_head": by_head, "rubric_grades_recorded": True})

    def _update_delivery(self, evidence: "RubricGrade") -> None:
        self.refresh_from_db(fields=["delivery"])
        key = repository_key(evidence.get("repository", ""))
        if self.status == self.Status.PASS and key:
            self.delivery[key] = delivery_at(
                self.rubric.ticket, key, self.reviewed_sha, evidence.get("dependencies", []), self.text_hash
            )
        elif self.status == self.Status.FAIL:
            if key:
                self.delivery.pop(key, None)
            else:
                self.delivery.clear()

    def unverified_reason(self) -> str:
        """Why this criterion is not a cited PASS by an independent grader, or ``""``.

        The single home for per-criterion truth: :meth:`is_verified`,
        :meth:`is_passing_at` and :meth:`Rubric.unverified_reason` all read the same
        ordered :data:`_CRITERION_RUNGS`, so the rubric-level refusal can never
        disagree with the criterion-level predicate.
        """
        for rung in _CRITERION_RUNGS:
            if rung.matches(self):
                return rung.reason
        return ""

    def is_verified(self) -> bool:
        """True iff this criterion is a CITED PASS by an independent grader, ignoring the head bind."""
        return not self.unverified_reason()

    def is_passing_at(self, head_sha: str) -> bool:
        """True iff this criterion :meth:`is_verified` AND its grade is bound to ``head_sha``."""
        extra = Ticket.objects.get(pk=self.rubric.ticket.pk).extra or {}
        if extra.get("rubric_grades_recorded"):
            by_head = extra.get("rubric_grades_by_head") or {}
            grade = by_head.get(head_sha.strip().lower(), {}).get(str(self.pk)) if isinstance(by_head, dict) else None
            return bool(
                isinstance(grade, dict)
                and grade.get("status") == self.Status.PASS
                and str(grade.get("rationale", "")).strip()
                and is_independent_reviewer_identity(str(grade.get("grader_identity", "")).strip())
            )
        return self.is_verified() and self.reviewed_sha == head_sha.strip().lower()


@dataclass(frozen=True)
class _CriterionRung:
    """One rung of the unverified ladder: what disqualifies a criterion, and how it reads."""

    matches: "Callable[[RubricCriterion], bool]"
    reason: str
    remedy: str

    def message(self, offending: "list[RubricCriterion]", total: int) -> str:
        return f"{len(offending)} of {total} criteria are {self.reason} — {_named(offending)} — {self.remedy}"


def _named(criteria: "list[RubricCriterion]") -> str:
    return ", ".join(f"#{criterion.ordinal} {criterion.text[:60]!r}" for criterion in criteria)


_FAIL_RUNG = _CriterionRung(
    matches=lambda c: c.status == RubricCriterion.Status.FAIL,
    reason="graded FAIL",
    remedy="every criterion must PASS",
)

#: The ladder, in refusal order. ``Rubric.unverified_reason`` reports the FIRST rung any
#: criterion trips; a waived rubric evaluates only :data:`_FAIL_RUNG`.
_CRITERION_RUNGS: tuple[_CriterionRung, ...] = (
    _CriterionRung(
        matches=lambda c: c.status == RubricCriterion.Status.PENDING,
        reason="ungraded (fail-closed)",
        remedy="every criterion must be graded",
    ),
    _FAIL_RUNG,
    _CriterionRung(
        matches=lambda c: not c.rationale.strip(),
        reason="graded PASS with no rationale",
        remedy=(
            "a PASS must cite what proves it (a unit, integration, functional or e2e test; free-form prose naming it)"
        ),
    ),
    _CriterionRung(
        matches=lambda c: not is_independent_reviewer_identity(c.grader_identity.strip()),
        reason="graded by an identity that is not a recognised independent verifier",
        remedy="a rubric is graded by an INDEPENDENT verifier, never the maker",
    ),
)


def _stale_reason(criteria: "list[RubricCriterion]", head_sha: str) -> str:
    """The merge-time rung: a grade bound to a head the branch has since moved off."""
    target = head_sha.strip().lower()
    stale = [criterion for criterion in criteria if criterion.reviewed_sha != target]
    if not stale:
        return ""
    recorded = stale[0].reviewed_sha
    return (
        f"{len(stale)} of {len(criteria)} criteria were graded against head "
        f"{recorded[:8] or recorded!r}, not the current head {target[:8] or target!r} — {_named(stale)} — the grade "
        f"is stale (force-push / new commits); re-grade at the current SHA"
    )
