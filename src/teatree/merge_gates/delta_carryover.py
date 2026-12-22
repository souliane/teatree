"""A push that only deletes whole test functions or changes generated docs carries the review to its new head."""

import ast
import datetime as dt
import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

from django.db import transaction
from django.db.models import Q

from teatree.approvals.authorizing_verdict import passing_verdict_at
from teatree.core.gates.anti_vacuity_gate import is_bound_to, is_complete, recorded_attestation
from teatree.core.models import MRReviewLock, ReviewVerdict, Rubric, Ticket
from teatree.core.models.review_verdict import ReviewVerdictError
from teatree.core.models.rubric import RubricError
from teatree.core.models.types import RubricGrade
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)


class ForgeReads(Protocol):
    def compare(self, base: str, head: str) -> RawAPIDict: ...

    def file_text(self, path: str, ref: str) -> str: ...


_TEST_PREFIX = "test_"
_GENERATED_DOC_ROOTS = ("docs/generated", "docs/generated", "docs/generated")
_GENERATED_DOC_SUFFIXES = frozenset({".md", ".json", ".html"})
_REFUSAL_KEY = "delta_carry_refusal"


@dataclass(frozen=True, slots=True)
class FileDelta:
    path: str
    old_path: str
    new_file: bool
    renamed: bool
    added_lines: int
    removed_lines: int
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class CarryResult:
    carried: bool
    reason: str = ""

    @classmethod
    def refused(cls, reason: str) -> "CarryResult":
        return cls(carried=False, reason=reason)


def _is_test(node: ast.stmt) -> bool:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(_TEST_PREFIX)


def _is_inert(node: ast.stmt) -> bool:
    return isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))


@dataclass(slots=True)
class _Module:
    tests: dict[str, str]
    code: list[str]
    imports: set[str]
    headers: dict[str, str]

    @classmethod
    def parse(cls, source: str) -> "_Module":
        module = cls({}, [], set(), {})
        module._collect(ast.parse(source).body, "")
        return module

    def _collect(self, body: Sequence[ast.stmt], scope: str) -> None:
        for node in body:
            if _is_test(node):
                self.tests[f"{scope}{getattr(node, 'name', '')}"] = ast.dump(node)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                self.imports.add(ast.dump(node))
            elif isinstance(node, ast.ClassDef):
                self._collect_class(node, scope)
            elif not _is_inert(node):
                self.code.append(ast.dump(node))

    def _collect_class(self, node: ast.ClassDef, scope: str) -> None:
        held = _Module({}, [], set(), {})
        held._collect(node.body, f"{scope}{node.name}.")
        self.tests |= held.tests
        self.imports |= held.imports
        self.headers |= held.headers
        header = ast.dump(
            ast.ClassDef(
                name=node.name,
                bases=node.bases,
                keywords=node.keywords,
                body=[],
                decorator_list=node.decorator_list,
                type_params=node.type_params,
            )
        )
        self.headers[f"{scope}{node.name}"] = header
        if held.code:
            self.code.extend([header, *held.code])


def is_test_path(path: str) -> bool:
    parts = PurePosixPath(path)
    return (
        parts.suffix == ".py"
        and parts.name != "conftest.py"
        and (parts.name.startswith(_TEST_PREFIX) or "tests" in parts.parts)
    )


def test_fingerprints(source: str) -> dict[str, str]:
    return dict(_Module.parse(source).tests) if source else {}


def test_names(source: str) -> set[str]:
    return set(test_fingerprints(source))


def changed_test_names(before: str, after: str) -> list[str]:
    """The test functions *after* adds or changes against *before*, qualified by their class."""
    old, new = _Module.parse(before).tests, _Module.parse(after).tests
    return sorted(name for name, tree in new.items() if old.get(name) != tree)


def _proven_in(node_id: str) -> tuple[str, str]:
    path, _, rest = node_id.partition("::")
    return path, ".".join(rest.partition("[")[0].split("::"))


def _is_repo_relative(path: str) -> bool:
    posix = PurePosixPath(path)
    return bool(path) and str(posix) == path and not posix.is_absolute() and ".." not in posix.parts


def _names_in(source: str) -> set[str]:
    try:
        return test_names(source)
    except SyntaxError:
        return set()


def unresolved_proven(proven_tests: Collection[str], base_text: Callable[[str], str]) -> list[str]:
    """The *proven_tests* entries that name no test function in the base source of a repo-relative path."""
    names: dict[str, set[str]] = {}
    unresolved = []
    for node_id in proven_tests:
        path, name = _proven_in(node_id)
        if name and _is_repo_relative(path) and path not in names:
            names[path] = _names_in(base_text(path))
        if name not in names.get(path, ()):
            unresolved.append(node_id)
    return unresolved


def _shape_refusal(delta: FileDelta) -> str:
    if not is_test_path(delta.path):
        return f"{delta.path} is not a test module"
    if delta.new_file or delta.renamed:
        return f"{delta.path} is new or renamed"
    return f"{delta.path} gains {delta.added_lines} line(s)" if delta.added_lines else ""


def _code_refusal(delta: FileDelta, proven: Collection[tuple[str, str]]) -> str:
    try:
        before, after = _Module.parse(delta.before), _Module.parse(delta.after)
    except SyntaxError:
        return f"{delta.path} does not parse"
    if before.code != after.code:
        return f"{delta.path} changes code outside its test functions"
    if not after.headers.items() <= before.headers.items():
        return f"{delta.path} changes the decorators or bases of a class"
    if not after.imports <= before.imports:
        return f"{delta.path} adds an import"
    if edited := [name for name, tree in after.tests.items() if before.tests.get(name) != tree]:
        return f"{delta.path} edits or adds {min(edited)}"
    deleted = before.tests.keys() - after.tests.keys()
    removed = {name for (path, name) in proven if path == delta.path and name in deleted}
    return f"{delta.path} deletes the proven test {min(removed)}" if removed else ""


def _is_generated_doc(path: str) -> bool:
    posix = PurePosixPath(path)
    return (
        _is_repo_relative(path)
        and posix.suffix in _GENERATED_DOC_SUFFIXES
        and any(posix.is_relative_to(root) for root in _GENERATED_DOC_ROOTS)
    )


def _file_refusal(delta: FileDelta, proven: Collection[tuple[str, str]]) -> str:
    if _is_generated_doc(delta.path) and _is_generated_doc(delta.old_path):
        return ""
    return _shape_refusal(delta) or _code_refusal(delta, proven)


def deletion_only_refusal(deltas: Sequence[FileDelta], proven_tests: Collection[str]) -> str:
    """Why *deltas* is not a push that only deletes whole test functions, or ``""`` when it is."""
    if not deltas:
        return "the push changes no file"
    proven = {_proven_in(node_id) for node_id in proven_tests}
    return next((reason for delta in deltas if (reason := _file_refusal(delta, proven))), "")


def _chain_refusal(comparison: RawAPIDict, base: str, head: str) -> str:
    commits = [commit for commit in comparison.get("commits") or [] if isinstance(commit, dict)]
    parents = {str(commit.get("id")): list(commit.get("parent_ids") or []) for commit in commits}
    if not commits or head not in parents:
        return f"{head[:8]} does not descend from {base[:8]}"
    if any(len(chain) != 1 for chain in parents.values()):
        return "a merge commit sits between the two heads"
    walked, tip = 0, head
    while tip in parents:
        tip, walked = parents[tip][0], walked + 1
    return "" if tip == base and walked == len(parents) else f"{head[:8]} is not a straight line from {base[:8]}"


def _delta_of(merge_request: ForgeReads, entry: RawAPIDict, base: str, head: str) -> FileDelta:
    path = str(entry.get("new_path") or entry.get("old_path") or "")
    old_path = str(entry.get("old_path") or path)
    lines = str(entry.get("diff") or "").splitlines()
    deleted = bool(entry.get("deleted_file"))
    return FileDelta(
        path=path,
        old_path=old_path,
        new_file=bool(entry.get("new_file")),
        renamed=bool(entry.get("renamed_file")),
        added_lines=sum(1 for line in lines if line.startswith("+") and not line.startswith("+++")),
        removed_lines=sum(1 for line in lines if line.startswith("-") and not line.startswith("---")),
        before=merge_request.file_text(old_path, base),
        after="" if deleted else merge_request.file_text(path, head),
    )


def _read_deltas(merge_request: ForgeReads, base: str, head: str) -> tuple[list[FileDelta], str]:
    comparison = merge_request.compare(base, head)
    if refusal := _chain_refusal(comparison, base, head):
        return [], refusal
    entries = [entry for entry in comparison.get("diffs") or [] if isinstance(entry, dict)]
    if comparison.get("compare_timeout") or any(entry.get("too_large") or entry.get("collapsed") for entry in entries):
        return [], "the forge did not return the whole diff"
    return [_delta_of(merge_request, entry, base, head) for entry in entries], ""


def _newest_merge_safe_head(ref: PrRef, head: str) -> str:
    rows = ReviewVerdict.objects.filter(
        slug__iexact=ref.slug, pr_id=ref.pr_id, verdict=ReviewVerdict.Verdict.MERGE_SAFE
    )
    newest = rows.exclude(reviewed_sha=head).order_by("-recorded_at").first()
    return "" if newest is None else newest.reviewed_sha


def _grades_at(ticket: Ticket, rubric: Rubric, base: str) -> dict[str, list[RubricGrade]]:
    by_head = (Ticket.objects.get(pk=ticket.pk).extra or {}).get("rubric_grades_by_head") or {}
    at_base = by_head.get(base) if isinstance(by_head, dict) else None
    by_grader: dict[str, list[RubricGrade]] = {}
    for criterion in rubric.criteria.all():
        grade = at_base.get(str(criterion.pk)) if isinstance(at_base, dict) else None
        if isinstance(grade, dict):
            by_grader.setdefault(str(grade.get("grader_identity", "")), []).append(
                RubricGrade(
                    ordinal=criterion.ordinal,
                    status=str(grade.get("status", "")),
                    rationale=str(grade.get("rationale", "")),
                )
            )
    return by_grader


def _carry(ticket: Ticket, verdict: ReviewVerdict, deltas: Sequence[FileDelta], base: str, head: str) -> None:
    attestation = recorded_attestation(ticket, base)
    rubric = Rubric.objects.filter(ticket=ticket).first()
    with transaction.atomic():
        if refusal := _hold_refusal(verdict, head):
            raise ReviewVerdictError(refusal)
        for passed in ReviewVerdict.objects.verdicts_at(slug=verdict.slug, pr_id=verdict.pr_id, head_sha=base):
            if passed.is_merge_safe():
                passed.carry_forward(reviewed_sha=head)
        if rubric is not None:
            for grader, grades in _grades_at(ticket, rubric, base).items():
                rubric.apply_grades(grades, grader_identity=grader, reviewed_sha=head)
        ticket.record_anti_vacuity_attestation(
            head,
            str(attestation.get("ac_coverage", "")),
            list(attestation.get("proven_tests", [])),
            no_new_tests=bool(attestation.get("no_new_tests")),
        )
        ticket.merge_extra(
            append_to_lists={
                "delta_carryovers": [
                    {
                        "from": base,
                        "to": head,
                        "files": [delta.path for delta in deltas],
                        "deleted_lines": sum(delta.removed_lines for delta in deltas),
                        "at": dt.datetime.now(dt.UTC).isoformat(),
                    }
                ]
            }
        )


def _unresolved_refusal(
    merge_request: ForgeReads, deltas: Sequence[FileDelta], proven: Collection[str], base: str
) -> str:
    before = {delta.path: delta.before for delta in deltas}
    unresolved = unresolved_proven(proven, lambda path: before.get(path) or merge_request.file_text(path, base))
    return (
        f"the attestation names {min(unresolved)[:60]!r}, which resolves to no test at the base" if unresolved else ""
    )


def _remembered_refusal(ticket: Ticket, head: str) -> str:
    remembered = (Ticket.objects.get(pk=ticket.pk).extra or {}).get(_REFUSAL_KEY)
    return str(remembered.get("reason", "")) if isinstance(remembered, dict) and remembered.get("head") == head else ""


def _hold_refusal(passed: ReviewVerdict, head: str) -> str:
    holds = ReviewVerdict.objects.for_pr(passed.slug, passed.pr_id).filter(verdict=ReviewVerdict.Verdict.HOLD)
    seen = Q(reviewed_sha__in=[head.strip().lower(), passed.reviewed_sha]) | Q(recorded_at__gte=passed.recorded_at)
    standing = holds.filter(seen).first()
    return "" if standing is None else f"a hold from {standing.reviewer_identity} stands at {standing.reviewed_sha[:8]}"


def _precondition_refusal(ticket: Ticket, ref: PrRef, base: str) -> str:
    in_flight = MRReviewLock.active_lock_for(slug=ref.slug, pr_id=ref.pr_id)
    expired = MRReviewLock.expired_unresolved_lock_for(slug=ref.slug, pr_id=ref.pr_id)
    if in_flight or expired:
        return "a review is in flight"
    attestation = recorded_attestation(ticket, base)
    if not (is_bound_to(attestation, base) and is_complete(attestation)):
        return f"no complete anti-vacuity attestation at {base[:8]}"
    rubric = Rubric.objects.filter(ticket=ticket).first()
    return f"the rubric is not fully passed at {base[:8]}" if rubric and not rubric.is_fully_passed_at(base) else ""


def carry_over_deletion_only(merge_request: ForgeReads, *, ticket: Ticket, ref: PrRef, head: str) -> CarryResult:
    base = _newest_merge_safe_head(ref, head)
    verdict = passing_verdict_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=base) if base else None
    if verdict is None:
        return CarryResult.refused("no standing merge_safe review at an earlier head")
    if refusal := _hold_refusal(verdict, head) or _precondition_refusal(ticket, ref, base):
        return CarryResult.refused(refusal)
    if remembered := _remembered_refusal(ticket, head):
        return CarryResult.refused(remembered)
    deltas, refusal = _read_deltas(merge_request, base, head)
    proven = recorded_attestation(ticket, base).get("proven_tests", [])
    if (
        refusal := refusal
        or deletion_only_refusal(deltas, proven)
        or _unresolved_refusal(merge_request, deltas, proven, base)
    ):
        ticket.merge_extra(set_keys={_REFUSAL_KEY: {"head": head, "reason": refusal}})
        return CarryResult.refused(refusal)
    try:
        _carry(ticket, verdict, deltas, base, head)
    except (ReviewVerdictError, RubricError) as refused:
        logger.warning("delta carry-over refused at %s: %s", head[:8], refused)
        return CarryResult.refused(f"the carry was refused: {refused}")
    return CarryResult(carried=True, reason=f"only deleted tests or generated docs since {base[:8]}")
