"""Whether a colleague, or the owner's order, lets a product merge: ``approvals/colleague_approval.py`` decides."""

import ast

from tests.conformance._src_tree import package_modules, walk_nodes
from tests.conformance.test_approval_check_has_one_home import compares_approvals_left

HOME = "approvals/colleague_approval.py"
ENTRY_POINT = "colleague_approver_at"
#: Each question the home answers, with the number of arguments a caller hands it.
QUESTIONS = {ENTRY_POINT: 2, "clearing_reviewer_at": 2, "renovate_refusal": 2, "order_stands_in": 2, "approval_rule": 2}
#: The owner's order is read in core, so the merge gate that may not import the overlay reads the same one.
ORDER_HOME = "core/owner_order.py"
ORDER_QUESTION = {"owner_order": 1}
#: The three that answer who lets it merge; a gate may add the order to its own reading of the forge's approval rules.
APPROVER_QUESTIONS = frozenset({ENTRY_POINT, "clearing_reviewer_at", "renovate_refusal"})
WRITER_GATES = "forge_writer/owner_gate.py"
ORDER_GATE = "PRODUCT_APPROVAL_GATE"
#: The order home asks whether a grant names the gate; the recorder only reads back the one it has just recorded.
ORDER_READERS = {ORDER_HOME, "loop/owner_grant_recorder.py"}
#: The modules that decide whether an approval at the head counts: the forge's facts decide, never a registry list.
APPROVAL_DECIDERS = (HOME, "approvals/admin_merge_approval.py", WRITER_GATES)
REGISTRY_LISTS = frozenset({"admins", "admin_handles", "self_identity_set", "operator_identity_aliases"})


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _definitions(modules: dict[str, ast.Module]) -> list[tuple[str, str]]:
    return sorted(
        (node.name, relative)
        for relative, tree in modules.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name in QUESTIONS
    )


def test_each_question_about_who_lets_it_merge_is_defined_once_in_the_home() -> None:
    assert _definitions(package_modules()) == sorted((name, HOME) for name in QUESTIONS)


def test_the_rule_sees_a_second_definition_of_a_question_beside_the_home() -> None:
    planted = ast.parse("def renovate_refusal(merge_request, head):\n    return ''\n")

    assert _definitions({"example/planted.py": planted}) == [("renovate_refusal", "example/planted.py")]


def test_the_owners_order_is_defined_once_in_core() -> None:
    defined = sorted(
        (node.name, relative)
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name in ORDER_QUESTION
    )

    assert defined == [("owner_order", ORDER_HOME)]


def test_no_caller_hands_the_home_its_own_set_of_who_is_ours() -> None:
    handed = [
        f"{relative}:{node.lineno}"
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and (arity := {**QUESTIONS, **ORDER_QUESTION}.get(_called_name(node))) is not None
        and (len(node.args) != arity or node.keywords)
    ]

    assert handed == []


def _registry_list_reads(modules: dict[str, ast.Module]) -> dict[str, list[int]]:
    return {
        relative: lines
        for relative in APPROVAL_DECIDERS
        if relative in modules
        and (
            lines := [
                node.lineno
                for node in walk_nodes(modules[relative])
                if (isinstance(node, ast.Call) and _called_name(node) in REGISTRY_LISTS)
                or (isinstance(node, ast.Attribute) and node.attr == "user_identity_aliases")
            ]
        )
    }


def test_no_approval_decider_reads_the_registry_admin_list() -> None:
    assert _registry_list_reads(package_modules()) == {}


def test_the_rule_sees_a_registry_admin_list_read_in_an_approval_decider() -> None:
    planted = ast.parse("allowed = ConfiguredOperators.admins()\n")

    assert _registry_list_reads({HOME: planted}) == {HOME: [1]}


def _calls_the_home(tree: ast.Module) -> bool:
    asked = (_called_name(node) for node in walk_nodes(tree) if isinstance(node, ast.Call))
    return not APPROVER_QUESTIONS.isdisjoint(asked)


def _second_approval_rules(modules: dict[str, ast.Module]) -> set[str]:
    return {
        relative
        for relative, tree in modules.items()
        if relative != HOME and _calls_the_home(tree) and compares_approvals_left(tree)
    }


def test_a_module_asking_the_home_runs_no_approval_rule_of_its_own() -> None:
    assert _second_approval_rules(package_modules()) == set()


def test_the_rule_sees_a_second_approval_rule_beside_the_home() -> None:
    planted = ast.parse(
        "approver = colleague_approver_at(merge_request, head)\n"
        "owner_approved = not approver and merge_request.approvals().get('approvals_left') == 0\n"
    )

    assert _second_approval_rules({"example/planted.py": planted}) == {"example/planted.py"}


def test_only_the_order_home_asks_whether_a_grant_orders_a_product_merge() -> None:
    readers = {
        relative
        for relative, tree in package_modules().items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and _called_name(node) == "naming"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == ORDER_GATE
    }

    assert readers == ORDER_READERS


def test_the_writer_counts_the_forge_s_approvals_the_worker_signed_and_never_reads_settings_itself() -> None:
    tree = package_modules()[WRITER_GATES]
    named = {node.attr for node in walk_nodes(tree) if isinstance(node, ast.Attribute)}
    imported = {
        node.module or ""
        for node in walk_nodes(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("teatree.config")
    }

    assert {"independent_approvers_at_head", "counted_approvers"} <= named
    assert imported == {"teatree.config.repos_row"}


def test_the_clear_asks_the_merge_rule_through_one_seam() -> None:
    modules = package_modules()
    defined = [
        relative
        for relative, tree in modules.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "counted_approver_at"
    ]
    callers = sorted(
        {
            relative
            for relative, tree in modules.items()
            for node in walk_nodes(tree)
            if isinstance(node, ast.Call) and _called_name(node) == "counted_approver_at"
        }
    )

    assert defined == ["core/review/approved_head.py"]
    assert callers == ["core/management/commands/_clear_preflight.py"]
