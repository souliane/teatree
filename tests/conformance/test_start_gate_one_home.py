"""One admin start gate: every function that creates a task asks it, and one module keeps the approval."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules, walk_nodes

RECORD_HOME = "core/models/ticket_start_record.py"
CARD_HOME = "core/intake/ticket_start_approval.py"
OPTIONS_HOME = "core/intake/start_card_options.py"
MINT_HOME = "core/factory/phase_task_mint.py"
MINT_REFUSALS = "refuse_mint"
GATE_CALLS = frozenset({"refuse_unapproved_start", "start_refusal", "is_live_message", MINT_REFUSALS})
TASK_NAMES = frozenset({"Task", "task_model"})
CREATES = frozenset({"create", "bulk_create", "get_or_create", "update_or_create"})
# Each must stay visible to the detector, so a creation it can no longer see fails here, not silently.
KNOWN_CREATORS = frozenset(
    {
        (MINT_HOME, "mint_task"),
        ("core/models/auto_review_dispatch.py", "_create_reviewing_task"),
        ("core/models/critic_dispatch.py", "_create_critic_task"),
        ("core/models/directive_dispatch.py", "_create_interpret_task"),
        ("core/models/task.py", "spawn_child_tasks"),
        ("core/models/task_handoff.py", "_continuation_child"),
        ("core/task_parts/split.py", "_create_part"),
        ("loop/scanners/phase_cadence.py", "queue_task"),
        ("loop/slack_answer/orchestration.py", "dispatch_work"),
    }
)
# Carries out an ask the admin filed from their own live message.
ADMIN_MESSAGE_WORKERS = frozenset({("ops/models/owner_ask_dispatch.py", "_start_worker")})


def _creates_a_task(call: ast.Call) -> bool:
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in CREATES and isinstance(func.value, ast.Attribute)):
        return False
    manager = func.value
    if manager.attr == "tasks":
        return True
    return manager.attr == "objects" and isinstance(manager.value, ast.Name) and manager.value.id in TASK_NAMES


def _called_names(node: ast.AST) -> set[str]:
    return {
        call.func.id if isinstance(call.func, ast.Name) else call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name | ast.Attribute)
    }


def _task_creating_functions() -> list[tuple[str, str, bool]]:
    found = []
    for path, tree in src_modules():
        if "migrations" in path.parts:
            continue
        for function in walk_nodes(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if any(isinstance(node, ast.Call) and _creates_a_task(node) for node in ast.walk(function)):
                found.append(
                    (str(path.relative_to(SRC_DIR)), function.name, bool(_called_names(function) & GATE_CALLS))
                )
    return found


def test_every_function_that_creates_a_task_asks_the_start_gate() -> None:
    creators = _task_creating_functions()
    ungated = {(module, name) for module, name, gated in creators if not gated} - ADMIN_MESSAGE_WORKERS

    missed = KNOWN_CREATORS - {(module, name) for module, name, _gated in creators}
    assert not missed, f"the detector no longer sees a known task creator: {sorted(missed)}"
    assert not ungated, f"a task is created without the admin start gate: {sorted(ungated)}"


def test_the_mint_refusals_ask_the_start_gate() -> None:
    mint = next(tree for path, tree in src_modules() if path.relative_to(SRC_DIR).as_posix() == MINT_HOME)
    refusals = next(node for node in ast.walk(mint) if isinstance(node, ast.FunctionDef) and node.name == MINT_REFUSALS)

    assert "refuse_unapproved_start" in _called_names(refusals)


def test_only_the_record_home_names_the_approval_keys() -> None:
    keys = {"start_approval", "never_start"}
    offenders = sorted(
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if any(isinstance(node, ast.Constant) and node.value in keys for node in walk_nodes(tree))
        and str(path.relative_to(SRC_DIR)) != RECORD_HOME
        and "migrations" not in path.parts
    )
    assert not offenders, f"a second module reads or writes the start approval: {offenders}"


def test_no_setting_switches_the_start_card_off() -> None:
    switches = sorted(
        str(path.relative_to(SRC_DIR))
        for path, _tree in src_modules()
        if "requires_start" in path.read_text(encoding="utf-8")
    )
    assert not switches, f"a switch can turn the admin start card off: {switches}"


def test_only_the_card_home_defines_the_start_options() -> None:
    definers = sorted(
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if any(isinstance(node, ast.Constant) and node.value == "not now" for node in walk_nodes(tree))
    )
    assert definers == [OPTIONS_HOME], f"a second start card defines its options: {definers}"


OPTION_READING_WIRING = frozenset({"core/modelkit/gate_registry.py", "ops/apps.py"})


def _names_the_option_reading(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == "CARD_OPTION_READING")
        or (isinstance(node, ast.Attribute) and node.attr == "CARD_OPTION_READING")
        or (isinstance(node, ast.Constant) and node.value == "card_option_reading")
        for node in walk_nodes(tree)
    )


def test_only_the_options_home_reads_an_answer_to_a_start_card() -> None:
    readers = {str(path.relative_to(SRC_DIR)) for path, tree in src_modules() if _names_the_option_reading(tree)}
    word_readers = {
        module
        for module, _scope, call in _calls(frozenset({"of"}))
        if ast.unparse(call.func).endswith("Verb.of") and module != OPTIONS_HOME
    }

    assert readers - OPTION_READING_WIRING == {OPTIONS_HOME}, f"a second module reads a start card answer: {readers}"
    assert not word_readers, f"a second module reads a start card answer by its words: {word_readers}"


def _writes_the_approval(tree: ast.Module) -> bool:
    def _is_key(node: ast.expr | None) -> bool:
        return isinstance(node, ast.Name) and node.id == "APPROVAL_KEY"

    return any(
        (isinstance(node, ast.Dict) and any(_is_key(key) for key in node.keys))
        or (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_key(node.slice))
        for node in walk_nodes(tree)
    )


def test_only_the_record_home_writes_the_start_approval() -> None:
    writers = sorted(str(path.relative_to(SRC_DIR)) for path, tree in src_modules() if _writes_the_approval(tree))

    assert writers == [RECORD_HOME], f"a second module writes the start approval: {writers}"


APPROVERS = {
    ("core/intake/ticket_start_approval.py", "CARD"): "an admin's yes on the start card",
    ("loop/persistence.py", "source"): "an intake payload carrying the approver and source start_issue was given",
    ("core/management/commands/do.py", "TERMINAL"): "a registered admin at a terminal",
    (
        "core/answering/admin_message_start.py",
        "ADMIN_MESSAGE",
    ): "the coordinator run answering an admin's stored, fresh Slack message that names the ticket",
    (
        "core/answering/on_behalf_order.py",
        "ADMIN_MESSAGE",
    ): "an admin's Slack order to post or approve on a merge request in the admin's name, which starts its review",
    ("loops/directive_loop/implement.py", "RATIFY_CARD"): "an admin's yes on the directive's ratify card",
}


def _called_name(call: ast.Call) -> str:
    return call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")


def _calls(names: frozenset[str]) -> list[tuple[str, str, ast.Call]]:
    """Every call of *names* under src: its module, its innermost enclosing function (or ``<module>``) and the call."""
    found: list[tuple[str, str, ast.Call]] = []

    def visit(node: ast.AST, module: str, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and _called_name(child) in names:
                found.append((module, scope, child))
            inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else scope
            visit(child, module, inner)

    for path, tree in src_modules():
        visit(tree, str(path.relative_to(SRC_DIR)), "<module>")
    return found


def _source_name(value: ast.expr) -> str:
    if isinstance(value, ast.Attribute):
        return value.attr
    return value.id if isinstance(value, ast.Name) else ast.unparse(value)


def _approvals_recorded() -> list[tuple[str, str, str]]:
    """One ``(module, function, source)`` per call that records a start approval, anywhere under src."""
    return [
        (
            module,
            scope,
            ",".join(_source_name(keyword.value) for keyword in call.keywords if keyword.arg == "source"),
        )
        for module, scope, call in _calls(frozenset({"approve_start", "approve_start_once"}))
    ]


def test_only_these_paths_record_a_start_approval_and_each_names_its_source() -> None:
    callers = [entry for entry in _approvals_recorded() if entry[0] != RECORD_HOME]

    assert {(module, source) for module, _scope, source in callers} == set(APPROVERS), (
        f"a path records a start approval that is not listed with its why: {callers}"
    )
    assert len(callers) == len(APPROVERS), f"a listed module records a start approval in more than one place: {callers}"


BEGINNERS = {
    ("core/intake/ticket_start_approval.py", "start_or_ask"),
    ("core/intake/ticket_start_approval.py", "_start"),
    ("core/intake/ticket_start_approval.py", "start_own_repair"),
    ("core/answering/admin_message_start.py", "_plan_started_ticket"),
    # The admin's "work on it anyway" answer on the ticket-not-wanted card.
    ("core/intake/ticket_wanted_park.py", "_work_on_it_anyway"),
}


def test_only_the_card_and_the_admin_message_route_begin_planning_for_an_approved_start() -> None:
    callers = {(module, scope) for module, scope, _ in _calls(frozenset({"begin_planning_if_early_author"}))}

    assert callers == BEGINNERS, f"another path begins planning for an approved start: {callers ^ BEGINNERS}"


ADMIN_START_HOME = "core/answering/admin_message_start.py"
ADMIN_START_DOOR = "mcp/ticket_start_tool.py"
ADMIN_START_INTERNALS = frozenset({"_start_one", "_message_behind", "_plan_started_ticket", "AdminStartMessage"})


def test_the_admin_message_route_has_one_public_door_and_one_caller() -> None:
    home = next(tree for path, tree in src_modules() if str(path.relative_to(SRC_DIR)) == ADMIN_START_HOME)
    public = {
        node.name
        for node in home.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and not node.name.startswith("_")
    }

    assert public == {"start_tickets"}, f"the admin message route has another public function: {public}"
    assert {module for module, _, _ in _calls(frozenset({"start_tickets"}))} == {ADMIN_START_DOOR}
    outside = {(module, scope) for module, scope, _ in _calls(ADMIN_START_INTERNALS) if module != ADMIN_START_HOME}
    assert not outside, f"something outside the route calls its internals: {outside}"


REVIEW_CLASS_NAMES = frozenset({"REVIEWER", "classed_as_colleague_request", "COLLEAGUE_ORIGINS"})
START_DECISION_NAMES = GATE_CALLS | {"start_approval", "approve_start", "approve_start_once"}
COLLEAGUE_CLASS_READERS = frozenset({RECORD_HOME, "core/models/ticket_external_review.py"})
PLANTED_SECOND_RULE = """
def may_start(ticket):
    return ticket.role == Ticket.Role.REVIEWER or start_refusal(ticket) is None
"""


def _referenced(node: ast.AST) -> set[str]:
    return {
        child.attr if isinstance(child, ast.Attribute) else child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Attribute | ast.Name)
    }


def _review_start_rules(tree: ast.AST) -> set[str]:
    return {
        function.name
        for function in walk_nodes(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        and REVIEW_CLASS_NAMES & (names := _referenced(function))
        and (START_DECISION_NAMES | {"_starts_with_its_merge_request"}) & names
    }


def test_only_the_record_home_decides_when_a_review_starts_without_a_card() -> None:
    assert _review_start_rules(ast.parse(PLANTED_SECOND_RULE)) == {"may_start"}, "the detector misses a planted rule"
    home = next(tree for path, tree in src_modules() if str(path.relative_to(SRC_DIR)) == RECORD_HOME)
    assert "_held" in _review_start_rules(home), "the record home no longer holds the review start rule"

    elsewhere = {
        (module, rule)
        for path, tree in src_modules()
        if (module := str(path.relative_to(SRC_DIR))) != RECORD_HOME
        for rule in _review_start_rules(tree)
    }
    readers = {
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if {"classed_as_colleague_request", "classed_to_start_without_author"} & _called_names(tree)
    }

    assert not elsewhere, f"a second rule decides when a review starts: {sorted(elsewhere)}"
    assert readers == COLLEAGUE_CLASS_READERS, f"another module reads the colleague class: {sorted(readers)}"


UNASKED_PREDICATE = "starts_without_approval"
ANCHOR_HELPERS = frozenset({"is_synthetic_loop_umbrella_url", "SYNTHETIC_LOOP_UMBRELLA_URL", "umbrella_row"})
PREDICATE_ASKERS = {(RECORD_HOME, "_held"), (CARD_HOME, "sweep"), (CARD_HOME, "_awaits_a_card")}
PLANTED_DRIFT = """
def sweep():
    for ticket in held:
        if ticket.issue_url.startswith(SYNTHETIC_LOOP_UMBRELLA_URL):
            continue
"""


def _functions(tree: ast.AST) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {node.name: node for node in walk_nodes(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_the_gate_and_the_card_sweep_ask_one_predicate_for_a_row_that_starts_unasked() -> None:
    planted = _functions(ast.parse(PLANTED_DRIFT))["sweep"]
    assert UNASKED_PREDICATE not in _called_names(planted), "the detector reads a planted second rule as the predicate"
    assert ANCHOR_HELPERS & _referenced(planted), "the detector misses a planted second rule"

    modules = {str(path.relative_to(SRC_DIR)): tree for path, tree in src_modules()}
    functions = {module: _functions(modules[module]) for module in {RECORD_HOME, CARD_HOME}}
    missing = {(module, name) for module, name in PREDICATE_ASKERS if name not in functions[module]}
    assert not missing, f"the start gate or the card sweep was renamed: {sorted(missing)}"
    not_asking = {
        (module, name)
        for module, name in PREDICATE_ASKERS
        if UNASKED_PREDICATE not in _called_names(functions[module][name])
    }
    assert not not_asking, f"a start decision does not ask {UNASKED_PREDICATE}: {sorted(not_asking)}"


def test_only_the_record_home_defines_the_predicate_and_reads_the_loop_anchor_for_it() -> None:
    definers = sorted(
        str(path.relative_to(SRC_DIR)) for path, tree in src_modules() if UNASKED_PREDICATE in _functions(tree)
    )
    assert definers == [RECORD_HOME], f"a second module defines the predicate: {definers}"

    modules = {str(path.relative_to(SRC_DIR)): tree for path, tree in src_modules()}
    for module, name in sorted(PREDICATE_ASKERS):
        function = _functions(modules[module])[name]
        assert not ANCHOR_HELPERS & _referenced(function), f"{module}:{name} reads the loop anchor itself"
    assert _anchor_readers(modules[RECORD_HOME]) == {LOOP_ROW_PARSE}, "the record home parses the loop anchor twice"


LOOP_ROW_PARSE = "_loop_row"
PLANTED_SECOND_PARSE = """
def _loop_row(ticket):
    return umbrella_row(ticket.issue_url)

class SelfRepair:
    def filed(ticket):
        kind, key = umbrella_row(ticket.issue_url)
        return kind == "owner-ask"
"""


def _anchor_readers(tree: ast.AST) -> set[str]:
    return {name for name, function in _functions(tree).items() if ANCHOR_HELPERS & _referenced(function)}


def test_one_parse_of_a_loop_row_serves_every_reader_of_its_kind_in_the_record_home() -> None:
    assert _anchor_readers(ast.parse(PLANTED_SECOND_PARSE)) == {LOOP_ROW_PARSE, "filed"}, "the planted copy is missed"
    record_home = {str(path.relative_to(SRC_DIR)): tree for path, tree in src_modules()}[RECORD_HOME]

    assert _anchor_readers(record_home) == {LOOP_ROW_PARSE}
