"""The per-head review claim state machine is spelled once: the models that share it inherit it."""

import ast
from pathlib import Path

import teatree.core.models as models_package

MODELS = Path(models_package.__file__).parent
CLAIMS = ("per_head_claim.py", "auto_review_dispatch.py", "self_pr_review_claim.py")
SHARED = frozenset({"saturated", "mark_resolved", "mark_unverified", "mark_refused", "_reclaim"})


def _definers(source: Path) -> dict[str, set[str]]:
    classes = [node for node in ast.parse(source.read_text(encoding="utf-8")).body if isinstance(node, ast.ClassDef)]
    return {
        cls.name: {n.name for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in SHARED} for cls in classes
    }


def test_each_shared_method_is_defined_in_exactly_one_class_across_the_claim_models() -> None:
    homes: dict[str, list[str]] = {name: [] for name in SHARED}
    for claim in CLAIMS:
        for class_name, defined in _definers(MODELS / claim).items():
            for name in defined:
                homes[name].append(f"{claim}:{class_name}")

    assert {name: len(where) for name, where in homes.items()} == dict.fromkeys(SHARED, 1), homes
