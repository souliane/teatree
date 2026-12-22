"""The two hand-session verbs each have one implementation: a second approve or a second merge record fails here."""

import ast
from collections.abc import Callable

from tests.conformance._src_tree import package_modules, walk_nodes

APPROVE_REQUEST_HOMES = {"approvals/operator_identity.py", "approvals/github_operator_approval.py"}
MERGE_RECORD_ROUTE_HOMES = {"forge_writer/relay.py", "forge_writer/urls.py"}
LEDGER_RECORD_CALLERS = {"forge_writer/guard.py", "forge_writer/hand_merge_record.py"}
HOOK_READER = {"core/management/commands/_hand_merge_record_commands.py"}


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _is_approve_verb(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "APPROVE" and getattr(node.value, "id", "") == "Verb"


def _builds_an_approve_request(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and _called_name(node) == "OwnerRequest"
        and (
            any(_is_approve_verb(argument) for argument in node.args[:1])
            or any(keyword.arg == "verb" and _is_approve_verb(keyword.value) for keyword in node.keywords)
        )
        for node in walk_nodes(tree)
    )


def _names_the_merge_record_route(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith("v1/merge-record")
        for node in walk_nodes(tree)
    )


def _calls_ledger_record(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Call) and _called_name(node) == "record_after" for node in walk_nodes(tree))


def _reads_the_record_hook(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "hand_merge_record" and isinstance(node.ctx, ast.Load)
        for node in walk_nodes(tree)
    )


def _holding(rule: Callable[[ast.Module], bool]) -> set[str]:
    return {relative for relative, tree in package_modules().items() if rule(tree)}


def test_an_owner_approve_request_is_built_in_one_module_per_forge() -> None:
    assert _holding(_builds_an_approve_request) == APPROVE_REQUEST_HOMES


def test_the_merge_record_route_is_named_by_the_relay_and_the_url_table_alone() -> None:
    assert _holding(_names_the_merge_record_route) == MERGE_RECORD_ROUTE_HOMES


def test_the_ledger_records_a_merge_after_the_fact_only_for_the_merge_record() -> None:
    assert _holding(_calls_ledger_record) == LEDGER_RECORD_CALLERS


def test_the_overlay_hook_that_keeps_the_record_is_read_by_the_one_command() -> None:
    assert _holding(_reads_the_record_hook) == HOOK_READER


def test_each_rule_sees_a_second_implementation() -> None:
    planted_approve = ast.parse("OwnerRequest(Verb.APPROVE, slug, iid, head, account)")
    planted_keyword_approve = ast.parse("OwnerRequest(verb=Verb.APPROVE, project=slug)")
    planted_route = ast.parse("client.post('/v1/merge-record', json=body)")
    planted_record = ast.parse("ledger.record_after(project=p, item=i, kind='merge', caller=c, written_as='')")
    planted_hook = ast.parse("overlay.hand_merge_record(ref, sha, who)")

    assert _builds_an_approve_request(planted_approve)
    assert _builds_an_approve_request(planted_keyword_approve)
    assert _names_the_merge_record_route(planted_route)
    assert _calls_ledger_record(planted_record)
    assert _reads_the_record_hook(planted_hook)
