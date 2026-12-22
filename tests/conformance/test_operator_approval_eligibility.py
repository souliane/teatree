import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file

_READERS = (
    ("cli/review/operator_approval.py", "_same_operator"),
    ("cli/review/operator_target.py", "consenting_operator"),
    ("core/models/operator_grant.py", "token_for"),
    ("core/operator_auth/operator_oauth.py", "start_approval_consent"),
    ("core/operator_auth/operator_oauth.py", "_admit_forge_account"),
)


def test_forge_approval_entry_points_share_operator_eligibility() -> None:
    for path, name in _READERS:
        module = parsed_file(SRC_DIR / path)
        function = next(node for node in ast.walk(module) if isinstance(node, ast.FunctionDef) and node.name == name)
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "may_use_forge_account"
            for node in ast.walk(function)
        ), (path, name)
        assert not any(
            (isinstance(node, ast.Attribute) and node.attr == "is_superuser")
            or (isinstance(node, ast.keyword) and node.arg == "superuser")
            for node in ast.walk(function)
        ), (path, name)


def test_operator_consent_selection_and_claim_use_the_live_reader() -> None:
    for path, name, reader in (
        ("core/models/on_behalf_consent.py", "select", "for_action"),
        ("core/models/on_behalf_consent.py", "claim", "for_action"),
        ("core/answering/on_behalf_order.py", "consents", "for_action"),
        ("core/models/operator_grant.py", "token_for", "select"),
        ("cli/review/operator_target.py", "consenting_operator", "select"),
        ("cli/review/operator_approval.py", "claim_publish_audit", "claim"),
        ("cli/review/operator_approval.py", "claim_publish_audit", "give_back"),
        ("approvals/person_orders.py", "spend", "claim"),
        ("approvals/person_act.py", "perform", "give_back"),
    ):
        module = parsed_file(SRC_DIR / path)
        function = next(node for node in ast.walk(module) if isinstance(node, ast.FunctionDef) and node.name == name)
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == reader
            for node in ast.walk(function)
        ), (path, name, reader)


def test_requester_and_consent_use_the_same_url_parser() -> None:
    for path, name in (
        ("cli/review/operator_target.py", "_matching_ticket"),
        ("core/models/on_behalf_approval.py", "canonical_on_behalf_target"),
        ("core/models/live_post_approval.py", "canonical_mr_scope"),
    ):
        module = parsed_file(SRC_DIR / path)
        function = next(node for node in ast.walk(module) if isinstance(node, ast.FunctionDef) and node.name == name)
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "pr_ref_from_url"
            for node in ast.walk(function)
        ), (path, name)
