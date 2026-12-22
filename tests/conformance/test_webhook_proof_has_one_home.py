"""A delivery's proof is checked in one module, read from its headers by its forge's arm alone, and served by one role.

A second HMAC comparison beside ``webhook_receiver/signature.py`` would be a second, drifting answer to
"is this delivery signed"; an App delivery's admission stays the installation ledger's; the project's own URL conf,
which the admin serves, mounts no hook route.
"""

import ast

from tests.conformance._src_tree import SRC_DIR, every_src_module

_PROOF_HOME = "teatree/webhook_receiver/signature.py"
_PROOF_CALLS = frozenset({"compare_digest", "new"})
_PROOF_HEADERS = {
    "X-Hub-Signature-256": "teatree/webhook_receiver/github_arm.py",
    "webhook-signature": "teatree/webhook_receiver/gitlab_arm.py",
}
_LEDGER = "teatree/core/models/github_app_installation.py"
_RECEIVING = ("teatree/webhook_receiver/", "teatree/core/views/")


def _hmac_calls(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "hmac"
        and node.attr in _PROOF_CALLS
        for node in ast.walk(tree)
    )


def _strings(tree: ast.Module) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _names(tree: ast.Module) -> set[str]:
    named = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return named | {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}


def test_the_receiving_code_compares_a_proof_in_one_module() -> None:
    comparing = [path for path, tree in every_src_module() if path.startswith(_RECEIVING) and _hmac_calls(tree)]

    assert comparing == [_PROOF_HOME]


def test_each_proof_header_is_read_by_its_forge_s_arm_alone() -> None:
    for header, arm in _PROOF_HEADERS.items():
        assert [path for path, tree in every_src_module() if header in _strings(tree)] == [arm], header


def test_the_lifecycle_table_of_app_deliveries_is_read_by_the_ledger_alone() -> None:
    assert [path for path, tree in every_src_module() if "LIFECYCLE_EVENTS" in _names(tree)] == [_LEDGER]


def test_the_receiver_asks_the_ledger_whether_an_app_delivery_is_admitted() -> None:
    arm = SRC_DIR / "webhook_receiver" / "github_arm.py"

    assert "admits_payload" in ast.unparse(ast.parse(arm.read_text(encoding="utf-8")))


def test_the_project_s_own_url_conf_mounts_no_hook_route() -> None:
    mounted = _strings(ast.parse((SRC_DIR / "urls.py").read_text(encoding="utf-8")))

    assert not any(route.startswith("hooks/") for route in mounted)


def test_a_second_comparison_and_a_second_reader_are_seen() -> None:
    assert _hmac_calls(ast.parse("hmac.compare_digest(a, b)"))
    assert not _hmac_calls(ast.parse("hashlib.sha256(b)"))
    assert "LIFECYCLE_EVENTS" in _names(ast.parse("from x import LIFECYCLE_EVENTS"))
