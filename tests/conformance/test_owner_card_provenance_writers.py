"""Only routes where a model wrote the card may mark an owner card as model-worded.

``DeferredQuestion.composed_at`` is what lets a card reach the owner's DM. If any other module could stamp it,
a template-built card would be posted again, so the writers are pinned to a closed set: the composer, the model's
own escalation-card recorder, the three routes that take a card an agent wrote itself (a headless stop's
envelope, ``questions record``, and the held-card raiser that releases that same card once the coordinator's
deadline passes), and the approve-exact-text step, whose card wording is fixed by code and must reach the owner
as written. The asking ladder is listed because it hands ``questions record``'s own stamp on to the row.
Clearing an old stamp invalidates model authorship; it does not claim it. Repairs may therefore clear a stamp,
while every fresh or unproven stamp still requires an authorized writer.
"""

import ast
from itertools import starmap
from pathlib import Path

import pytest

from tests._factory_owned import core_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"

#: Modules that may claim ``composed=True`` or write a non-null ``composed_at``.
COMPOSED_WRITERS = frozenset(
    {
        "core/models/deferred_question.py",
        "loop/owner_card_composer.py",
        "agents/reactive_envelope_recorders.py",
        "core/models/task_handoff.py",
        "core/management/commands/_questions_record_support.py",
        "core/escalation/raise_card.py",
        "core/asking/ladder.py",
    }
)


def _writes_provenance(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        return any(
            (keyword.arg == "composed_at" and not _literal_none(keyword.value))
            or (
                keyword.arg == "composed"
                and not (isinstance(keyword.value, ast.Constant) and keyword.value.value in {False, None})
            )
            for keyword in node.keywords
        )
    if isinstance(node, ast.Assign):
        return any(_assigns_stamp(target, node.value) for target in node.targets)
    if isinstance(node, ast.AnnAssign):
        return node.value is not None and _assigns_stamp(node.target, node.value)
    if isinstance(node, ast.AugAssign):
        return _assigns_stamp(node.target, None)
    return False


def _literal_none(value: ast.AST | None) -> bool:
    return isinstance(value, ast.Constant) and value.value is None


def _assigns_stamp(target: ast.AST, value: ast.AST | None) -> bool:
    if isinstance(target, ast.Attribute):
        return target.attr == "composed_at" and not _literal_none(value)
    if isinstance(target, ast.Starred):
        return _assigns_stamp(target.value, None)
    if isinstance(target, ast.Tuple | ast.List):
        if isinstance(value, ast.Tuple | ast.List) and len(target.elts) == len(value.elts):
            return any(starmap(_assigns_stamp, zip(target.elts, value.elts, strict=True)))
        return any(_assigns_stamp(item, None) for item in target.elts)
    return False


def _writers() -> set[str]:
    found: set[str] = set()
    for path in core_files(SRC):
        relative = path.relative_to(SRC).as_posix()
        if "/migrations/" in f"/{relative}":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(_writes_provenance(node) for node in ast.walk(tree)):
            found.add(relative)
    return found


def test_only_model_authored_routes_write_the_composition_stamp() -> None:
    assert _writers() <= COMPOSED_WRITERS


def test_every_allowed_writer_still_writes_it() -> None:
    assert _writers() == COMPOSED_WRITERS


@pytest.mark.parametrize(
    "source",
    [
        "DeferredQuestion.objects.filter(pk=1).update(composed_at=None)",
        "row.composed_at = None",
        "row.evidence, row.composed_at = evidence, None",
        "row.composed_at: datetime",
        "row = DeferredQuestion.record(question, composed=False)",
        "row = DeferredQuestion.record(question, composed=None)",
    ],
    ids=["clear-update", "clear-field", "clear-unpack", "annotation-only", "not-composed", "unset-composed"],
)
def test_clearing_provenance_does_not_claim_model_authorship(source: str) -> None:
    assert not any(_writes_provenance(node) for node in ast.walk(ast.parse(source)))


@pytest.mark.parametrize(
    "source",
    [
        "DeferredQuestion.objects.filter(pk=1).update(composed_at=timezone.now())",
        "row.composed_at = now",
        "row.composed_at += elapsed",
        "row.composed_at: datetime = now",
        "left = row.composed_at = now",
        "row.evidence, row.composed_at = evidence, now",
        "row.evidence, row.composed_at = values",
        "row = DeferredQuestion.record(question, composed=True)",
        "row = DeferredQuestion.record(question, composed=unknown)",
    ],
    ids=[
        "fresh-update",
        "unknown-field",
        "augment",
        "annotated-value",
        "chained",
        "unpacked",
        "unknown-unpack",
        "authored",
        "unknown-claim",
    ],
)
def test_fresh_or_unproven_authorship_still_requires_an_authorized_writer(source: str) -> None:
    assert any(_writes_provenance(node) for node in ast.walk(ast.parse(source)))
