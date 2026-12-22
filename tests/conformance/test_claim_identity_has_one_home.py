"""The terminal token and the ORM fence use the same claim identity."""

import ast

from tests.conformance._src_tree import SRC_DIR


def test_claim_token_and_renewal_share_the_identity_fields() -> None:
    for module, name in (("task_claim_identity", "claim_generation"), ("task_claim", "renew_lease")):
        claim = ast.parse((SRC_DIR / f"core/models/{module}.py").read_text())
        function = next(node for node in claim.body if isinstance(node, ast.FunctionDef) and node.name == name)
        assert any(
            isinstance(node, ast.Call) and ast.unparse(node.func) == "claim_fields" for node in ast.walk(function)
        )
