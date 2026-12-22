"""Every production task claim ranks its candidates with the one admission order."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

CLAIM = "claim_next_pending"
ORDER = "admission_claim_order"


def _ranks_with_the_admission_order(call: ast.Call) -> bool:
    return any(
        keyword.arg == "ordering"
        and isinstance(keyword.value, ast.Call)
        and ast.unparse(keyword.value.func).rpartition(".")[2] == ORDER
        for keyword in call.keywords
    )


def claims_in_another_order(root: Path) -> set[str]:
    return {
        f"{path.relative_to(root)}:{node.lineno}"
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == CLAIM
        and not _ranks_with_the_admission_order(node)
    }


def test_no_production_claim_ranks_its_candidates_another_way() -> None:
    assert claims_in_another_order(SRC_DIR) == set()


def test_the_scan_finds_a_claim_in_another_order(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "Task.objects.claim_next_pending(claimed_by='a')\n"
        "Task.objects.claim_next_pending(claimed_by='a', ordering=oldest_first())\n"
        "Task.objects.claim_next_pending(claimed_by='a', ordering=admission_claim_order())\n"
    )

    assert claims_in_another_order(tmp_path) == {"planted.py:1", "planted.py:2"}
