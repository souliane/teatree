"""What a reaction answer means for the ledger, which message a tick may go on and whose a tick is: one home each."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "loop/review_done_reactions.py"
CALLERS = {HOME, "loop/scanners/slack_broadcast_connect.py"}


def _calls(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
        for node in ast.walk(tree)
    )


def _reads_already_reacted(tree: ast.AST) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == "already_reacted" for node in ast.walk(tree))


def test_only_the_home_records_a_reaction_claim() -> None:
    recording = {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in parsed_modules(SRC_DIR)
        if _calls(tree, "record_reaction_claim")
    }

    assert recording == {HOME}


def test_both_reaction_callers_settle_through_the_home() -> None:
    modules = {path.relative_to(SRC_DIR).as_posix(): tree for path, tree in parsed_modules(SRC_DIR)}

    broadcast = "loop/scanners/slack_broadcast_connect.py"
    assert _calls(modules[broadcast], "settle_reaction_claim")
    for function in ("settle_reaction_claim", "emit_review_done_reactions"):
        entry = next(node for node in modules[HOME].body if isinstance(node, ast.FunctionDef) and node.name == function)
        assert _calls(entry, "_settled_outcome")
    assert _reads_already_reacted(modules["core/publishing/egress_observer.py"])
    assert not any(_reads_already_reacted(modules[caller]) for caller in CALLERS)


def _callers(name: str) -> set[str]:
    return {path.relative_to(SRC_DIR).as_posix() for path, tree in parsed_modules(SRC_DIR) if _calls(tree, name)}


def _definers(name: str) -> set[str]:
    return {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in parsed_modules(SRC_DIR)
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree))
    }


def test_both_reaction_callers_place_only_on_a_message_this_instance_handled() -> None:
    assert _definers("handled_here") == {"core/publishing/reaction_claims.py"}
    assert _callers("handled_here") == CALLERS


def test_whose_reaction_it_is_has_one_home_outside_the_slack_backend() -> None:
    readers = {module for module in _callers("has_own_reaction") if not module.startswith("backends/slack/")}

    assert readers == {"core/publishing/own_message_egress.py"}


def test_the_transition_and_review_reactions_record_permanent_refusals_in_one_place() -> None:
    assert _definers("record_permanent_refusal") == {"core/publishing/reaction_claims.py"}
    assert _callers("record_permanent_refusal") == {HOME, "backends/slack/egress.py", "core/on_behalf_egress.py"}
