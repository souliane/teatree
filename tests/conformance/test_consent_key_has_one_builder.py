"""A consent's key is built in one place, which names the forge: no module spells ``<project>!<number>`` for it.

``canonical_on_behalf_target`` is the one builder; ``on_behalf_order`` and the model module are its home. Anywhere
else, a consent row is looked up on ``target=`` only through the builder, and a hand-built ``"…!…"`` key never reaches
a consent reader or writer, so a GitLab merge request's consent cannot answer for a GitHub pull request.
"""

import ast

import pytest

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = {"teatree/core/models/on_behalf_approval.py", "teatree/core/answering/on_behalf_order.py"}
_MODELS = {"OnBehalfApproval", "OnBehalfAudit"}
_BUILDER = "canonical_on_behalf_target"
#: Consent readers and writers, with the position of the argument that is the consent's key.
_KEYED = {"consents": 0, "consenting_people": 0, "ordering_people": 0, "authorize_on_behalf": 0, "spend": 1}
_MODEL_KEYED = {"record", "consume", "matches", "has_unconsumed"}
_QUERIES = {"filter", "exclude", "get", "update_or_create", "get_or_create"}


def _root(node: ast.expr) -> str:
    while isinstance(node, ast.Attribute | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else ""


def _hand_built(node: ast.expr | None) -> bool:
    return isinstance(node, ast.JoinedStr) and "!" in ast.unparse(node)


def _built(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == _BUILDER


def _key_argument(call: ast.Call) -> ast.expr | None:
    if isinstance(call.func, ast.Attribute) and call.func.attr in _MODEL_KEYED and _root(call.func) in _MODELS:
        keyed = [kw.value for kw in call.keywords if kw.arg == "target"]
        return call.args[0] if call.args else next(iter(keyed), None)
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
    position = _KEYED.get(name)
    return call.args[position] if position is not None and len(call.args) > position else None


def violations(tree: ast.Module) -> list[str]:
    found: list[str] = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        if isinstance(call.func, ast.Attribute) and call.func.attr in _QUERIES and _root(call.func) in _MODELS:
            found += [
                f"line {kw.value.lineno}: target={ast.unparse(kw.value)}"
                for kw in call.keywords
                if kw.arg == "target" and not _built(kw.value)
            ]
        if _hand_built(_key_argument(call)):
            found.append(f"line {call.lineno}: {ast.unparse(call)}")
    return found


def test_no_module_but_the_home_builds_or_looks_up_a_consent_key_by_hand() -> None:
    found = {
        path.relative_to(SRC_DIR.parent).as_posix(): problems
        for path, tree in src_modules()
        if path.relative_to(SRC_DIR.parent).as_posix() not in _HOME and (problems := violations(tree))
    }

    assert found == {}


@pytest.mark.parametrize(
    ("source", "seen"),
    [
        ('consents(f"{repo}!{number}", "approve")', True),
        ('Consent.spend(person, f"{repo}!{number}", "approve")', True),
        ('OnBehalfApproval.record(f"{repo}!{n}", "approve", who)', True),
        ('OnBehalfApproval.objects.filter(target=target, action="approve")', True),
        ('consents(canonical_on_behalf_target(f"{repo}!{n}", forge="github"), "approve")', False),
        ("OnBehalfApproval.objects.filter(target=canonical_on_behalf_target(key), action=a)", False),
        ('OnBehalfApproval.record(target=f"{repo}!{n}", action="approve", approver_id=who)', True),
        ("OnBehalfAudit.objects.create(target=approval.target, action=approval.action)", False),
        ('Event.record(f"wedge on {where}! now")', False),
    ],
    ids=["reader", "spend", "record", "raw-lookup", "built", "built-lookup", "keyword-record", "audit-copy", "other"],
)
def test_a_second_builder_is_seen(source: str, *, seen: bool) -> None:
    assert bool(violations(ast.parse(source))) is seen
