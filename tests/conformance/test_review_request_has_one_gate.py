"""A review request is judged in one gate, its quiet waits are one set, and the e2e it owes has one judgement.

The live head every check binds to and that head's own review are read in ``review_ask_gate``, asked by the
``review_request_post`` command and by the two posters that ask again (a re-request after a push, a resume).
Whether a refusal waits quietly is the one set in ``review_request_waits``, read by both senders. The ship, the
CLEAR and the merge ask ``repo_e2e_refusal``.
"""

import ast

import pytest

from teatree.core.management.commands import review_request_check, review_request_post
from teatree.ops.management.commands import retire_foreign_review_requests
from tests.conformance._src_tree import calls, defining_sites, every_src_module, walk_nodes

HOME = "teatree/loop/scanners/review_ask_gate.py"
COMMAND = "teatree/core/management/commands/review_request_post.py"
GATES = "teatree/core/management/commands/_review_request_ticket_gates.py"
ASKING_AGAIN = frozenset(
    {"teatree/colleague_review/review_rerequest.py", "teatree/loop/scanners/review_request_resume.py"}
)
#: Each piece of the gate and the only modules that may call it.
GATE_CALLERS: dict[str, frozenset[str]] = {
    "bound_head": frozenset({HOME, COMMAND}),
    "review_gate_refusal": frozenset({HOME, COMMAND}),
    "hold_note_block": frozenset({HOME}),
    "hold_note_after_takeover": frozenset({HOME, GATES}),
    "take_over_hold_notes": frozenset({HOME}),
    "own_merge_request": frozenset({COMMAND}),
    "ask_review_again": ASKING_AGAIN,
}
WAITS_HOME = "teatree/core/review/review_request_waits.py"
WAIT_SETS = ("QUIET_WAITS", "OWN_WORK_WAITS")
SENDERS = ("teatree/colleague_review/first_review_request.py", "teatree/loop/scanners/review_request_send.py")
E2E_HOME = "teatree/core/merge/ticket_gates.py"
E2E_ENTRY = "repo_e2e_refusal"


def _callers(name: str) -> set[str]:
    return {path for path, tree in every_src_module() if calls(tree, name)}


def _assigns(tree: ast.Module, name: str) -> bool:
    return any(
        isinstance(target, ast.Name) and target.id == name
        for node in walk_nodes(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    )


def _reads(tree: ast.Module, name: str) -> bool:
    return any(isinstance(node, ast.Name) and node.id == name for node in walk_nodes(tree))


@pytest.mark.parametrize("gate", sorted(GATE_CALLERS))
def test_each_piece_of_the_review_ask_gate_is_called_only_where_it_belongs(gate: str) -> None:
    assert _callers(gate) == GATE_CALLERS[gate]


@pytest.mark.parametrize("name", WAIT_SETS)
def test_the_quiet_waits_are_defined_in_their_home_only(name: str) -> None:
    assert [path for path, tree in every_src_module() if _assigns(tree, name)] == [WAITS_HOME]


def test_both_senders_read_the_one_set_of_quiet_waits() -> None:
    trees = dict(every_src_module())

    assert [sender for sender in SENDERS if _reads(trees[sender], "QUIET_WAITS")] == list(SENDERS)


def test_the_e2e_judgement_is_asked_through_its_one_entry() -> None:
    home = dict(every_src_module())[E2E_HOME]
    asking = [
        node.name
        for node in ast.walk(home)
        if isinstance(node, ast.FunctionDef)
        and calls(ast.Module(body=node.body, type_ignores=[]), "evaluate_e2e_mandatory")
    ]

    assert asking == [E2E_ENTRY]
    assert _callers("evaluate_e2e_mandatory") == {E2E_HOME}


def test_check_post_and_retirement_share_the_owner_authorship_reader() -> None:
    assert review_request_check._owner_authorship is review_request_post._owner_authorship
    assert retire_foreign_review_requests._owner_authorship is review_request_post._owner_authorship


def _assigned_call(body: ast.Module, variable: str, callee: str) -> ast.Call:
    values = [
        node.value
        for node in ast.walk(body)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == variable for target in node.targets)
    ]
    (value,) = values
    assert isinstance(value, ast.Call)
    assert ast.unparse(value.func).split(".")[-1] == callee
    return value


def _published_text(body: ast.Module, message: ast.Call) -> str:
    (publish,) = (
        keyword.value
        for node in ast.walk(body)
        if isinstance(node, ast.Call) and message in node.args
        for keyword in node.keywords
        if keyword.arg == "publish"
    )
    (text,) = (
        keyword.value
        for node in ast.walk(publish)
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in {"post", "gated_channel_wire_call"}
        for keyword in node.keywords
        if keyword.arg == "text"
    )
    return ast.unparse(text)


def test_every_posted_review_request_is_rendered_in_the_review_channel_home() -> None:
    assert defining_sites("render_review_request") == ["teatree/core/review/review_request_text.py"]
    senders: set[str] = set()
    for path, tree in every_src_module():
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
            body = ast.Module(body=function.body, type_ignores=[])
            messages = (
                node
                for node in ast.walk(body)
                if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "ReviewChannelMessage"
            )
            for message in messages:
                arguments = {kw.arg: kw.value for kw in message.keywords}
                kind = arguments.get("kind")
                if not isinstance(kind, ast.Attribute) or kind.attr not in {"REQUEST", "FOLLOW_UP"}:
                    continue
                _assigned_call(body, "text", "render_review_request")
                expected = "text"
                if path == COMMAND:
                    routed = _assigned_call(body, "routed", "routed_channel_text")
                    (routing_text,) = (kw.value for kw in routed.keywords if kw.arg == "text")
                    assert ast.unparse(routing_text) == "text"
                    expected = "routed"
                assert ast.unparse(arguments["text"]) == expected, (path, function.name)
                assert _published_text(body, message) == expected, (path, function.name)
                senders.add(path)
    assert senders == ASKING_AGAIN | {COMMAND}
