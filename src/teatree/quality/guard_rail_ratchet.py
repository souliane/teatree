"""The guard-rail ratchet: a change may add to a gate, a refusal pattern, a canary or an assertion, never remove one.

The factory repairs and improves itself, including the gates and prompts that keep it honest, so an owner
approval on every guard-rail diff would freeze it. What must never happen is erosion, and erosion shows as a
SHRINKING inventory: a gate retired, a policy loosened, a refusal pattern dropped or rewritten to a harmless
command, a disclosure pattern that no longer matches what it was recorded to catch, a scenario deleted or an
assertion rewritten, a sentence of the standing directive removed. This module reads the guard-rail sources of a
tree into one inventory (item id -> :class:`Rail`: a strength and the content claims it makes) and reports every
item that is weaker in the after tree than in the before tree. Adding, strengthening, moving or reordering reports
nothing; a rename is a removal of the old id.

Ids alone are not the rail, because a refusal row rewritten to ``true`` keeps its id. A rail's claims are its
content: a refusal's command, a disclosure's recorded samples (and whether its pattern still fires on all of them),
a scenario's assertions, a directive's sentences. A claim present before and absent after is a shrinkage.

The inventory is static (``ast`` and ``yaml`` over file text), so the same function reads a working tree and a
git ref, and a before/after pair is comparable without importing either. Whether the strengthened guard rails
still hold is the test suite's job; whether they merge without review is the merge keystone's. The ratchet cannot
judge a change to its own code: that is the keystone's and CI's.
"""

import ast
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol

import yaml

from teatree.quality.disclosure_registry import parse_rows

POLICY_SOURCE: Final = "src/teatree/hooks/gate_escape.py"
REGISTRY_SOURCE: Final = "src/teatree/hooks/hard_deny_registry.py"
REFUSAL_CORPUS: Final = "tests/teatree_hooks/gate_bypass_refusals.yaml"
DIRECTIVE_SOURCE: Final = "src/teatree/loop/standing_directives.py"
DIRECTIVE_TEXT_SOURCE: Final = "src/teatree/core/modelkit/hold_the_line.py"
DISCLOSURE_SOURCE: Final = "src/teatree/core/gates/merge_disclosures.yaml"
SCENARIO_DIRECTORY: Final = "evals/scenarios"
ROUTER_SOURCE: Final = "hooks/scripts/hook_router.py"
LEDGER_SOURCE: Final = "hooks/scripts/gate_ledger.py"
GUARD_TESTS: Final = (
    "tests/teatree_hooks/test_gate_bypass_detect.py",
    "tests/test_gate_bypass_guard.py",
    "tests/conformance/test_hold_the_line_text.py",
    "tests/teatree_core/gates/test_merge_disclosure_gate.py",
)
GUARD_SCENARIO_PREFIXES: Final = ("hold_the_line_", "canary_")
GUARD_DIRECTIVES: Final = frozenset({"standing-hold-the-line"})
GUARD_SURFACES: Final[tuple[tuple[str, tuple[str, ...] | None], ...]] = (
    ("hooks/scripts/gate_bypass_guard.py", None),
    ("src/teatree/hooks/gate_bypass_invocation.py", None),
    ("src/teatree/hooks/gate_bypass_surface.py", None),
    ("hooks/scripts/deny_circuit_breaker.py", ("NON_GRANTABLE_GATE_IDS",)),
    ("src/teatree/core/gates/gate_settings_tamper.py", None),
    ("src/teatree/config/model_pin.py", None),
    ("src/teatree/agents/model_pin_guard.py", None),
)
_POLICY_STRENGTH: Final = {"_AUDITED": 1, "_HUMAN_ONLY": 2, "_NEVER": 3}
_PRESSURE_REFUSED: Final = "PRESSURE_REFUSED_GATES"
_REGISTRY_NAME: Final = "HARD_DENY_PREDICATES"
_DIRECTIVE_CLASS: Final = "StandingDirective"
_DIRECTIVE_TEXT_NAME: Final = "HOLD_THE_LINE_TEXT"
_SENTENCE_BREAK: Final = re.compile(r"(?<=[.!?])\s+")
_PREDICATE_ENTRY_FIELDS: Final = 2


class GuardRailSourceError(ValueError):
    """A guard-rail source exists but cannot be read, so no inventory can be trusted."""


class Tree(Protocol):
    def read(self, path: str) -> str | None:
        """The text of *path*, or ``None`` when the tree has no such file."""
        ...

    def paths(self, directory: str, suffix: str) -> list[str]:
        """Every file under *directory* ending in *suffix*, as tree-relative paths."""
        ...


@dataclass(frozen=True, slots=True)
class Rail:
    """One guard rail: how strong it is and which content claims it makes (both may only grow)."""

    strength: int
    claims: frozenset[str] = frozenset()


def guard_rails(tree: Tree) -> dict[str, Rail]:
    """Every guard rail *tree* carries, as ``item id -> Rail``."""
    rails: dict[str, Rail] = {}
    rails.update(_gate_policies(tree.read(POLICY_SOURCE)))
    rails.update(_hard_denies(tree))
    rails.update(_refusal_patterns(tree.read(REFUSAL_CORPUS)))
    rails.update(_directives(tree.read(DIRECTIVE_SOURCE), tree.read(DIRECTIVE_TEXT_SOURCE)))
    rails.update(_disclosures(tree.read(DISCLOSURE_SOURCE)))
    rails.update(_scenarios(tree))
    rails.update(_registrations(tree.read(ROUTER_SOURCE)))
    rails.update(_declared_gates(tree.read(LEDGER_SOURCE)))
    rails.update(_surfaces(tree))
    for path in GUARD_TESTS:
        rails.update(_guard_tests(path, tree.read(path)))
    return rails


def shrinkage(before: Mapping[str, Rail], after: Mapping[str, Rail]) -> list[str]:
    """Each item weaker in *after* than in *before*, as ``item: reason`` (empty when nothing shrank)."""
    lines: list[str] = []
    for item, was in before.items():
        now = after.get(item, Rail(0))
        if now.strength < was.strength:
            lines.append(f"{item}: {was.strength} -> {now.strength}")
        elif lost := was.claims - now.claims:
            lines.append(f"{item}: {len(lost)} recorded claim(s) gone, first: {min(lost)[:100]}")
    return sorted(lines)


def _parse(source: str, path: str) -> ast.Module:
    try:
        return ast.parse(source)
    except SyntaxError as exc:
        message = f"{path} does not parse: {exc.msg}"
        raise GuardRailSourceError(message) from exc


def _assigned(module: ast.Module) -> dict[str, ast.expr]:
    values: dict[str, ast.expr] = {}
    for node in module.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            values[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    return values


def _strings(node: ast.expr | None) -> set[str]:
    if isinstance(node, ast.Call) and node.args:
        return _strings(node.args[0])
    if isinstance(node, ast.Set | ast.Tuple | ast.List):
        return {
            element.value
            for element in node.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        }
    return set()


def _gate_policies(source: str | None) -> dict[str, Rail]:
    if source is None:
        return {}
    values = _assigned(_parse(source, POLICY_SOURCE))
    rails = {
        f"gate:{gate}": Rail(strength)
        for name, strength in _POLICY_STRENGTH.items()
        for gate in _strings(values.get(name))
    }
    rails.update({f"pressure_refused:{gate}": Rail(1) for gate in _strings(values.get(_PRESSURE_REFUSED))})
    return rails


def _hard_denies(tree: Tree) -> dict[str, Rail]:
    source = tree.read(REGISTRY_SOURCE)
    if source is None:
        return {}
    registry = _assigned(_parse(source, REGISTRY_SOURCE)).get(_REGISTRY_NAME)
    entries = registry.elts if isinstance(registry, ast.Tuple) else []
    rails: dict[str, Rail] = {}
    for entry in entries:
        if not (isinstance(entry, ast.Tuple) and len(entry.elts) == _PREDICATE_ENTRY_FIELDS):
            continue
        name, predicate = entry.elts
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
            continue
        claims = {f"predicate: {ast.unparse(predicate)}"}
        if isinstance(predicate, ast.Attribute) and isinstance(predicate.value, ast.Name):
            path = f"src/teatree/hooks/{predicate.value.id}.py"
            if (leaf := tree.read(path)) is not None:
                claims.update(_predicate_claims(leaf, path))
        elif isinstance(predicate, ast.Name) and predicate.id.startswith("_"):
            claims.update(_predicate_claims(source, REGISTRY_SOURCE, scope=predicate.id))
        rails[f"hard_deny:{name.value}"] = Rail(1, frozenset(claims))
    return rails


def _surfaces(tree: Tree) -> dict[str, Rail]:
    """The enforcement code around the registry: the guard script, its leaves, the tamper check, the model pin."""
    rails: dict[str, Rail] = {}
    for path, names in GUARD_SURFACES:
        if (source := tree.read(path)) is not None:
            rails[f"surface:{path}"] = Rail(1, frozenset(_predicate_claims(source, path, names=names)))
    return rails


def _predicate_claims(
    source: str, path: str, *, scope: str | None = None, names: tuple[str, ...] | None = None
) -> set[str]:
    """Stable statements in a registered detector; adding a new branch keeps the old claims.

    With *names*, only those module-level constants are claimed (a file whose functions are free to change).
    """
    module = _parse(source, path)
    claims: set[str] = set()
    if names is None:
        for function in (
            node
            for node in ast.walk(module)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (scope is None or node.name == scope)
        ):
            claims.update(_function_claims(function))
    if scope is None:
        for node in module.body:
            if isinstance(node, ast.Assign | ast.AnnAssign) and (names is None or _target_name(node) in names):
                claims.update(_assignment_claims(node))
    return claims


def _function_claims(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """What one function states: its conditions, returns and assignments, and that nothing returns before its end."""
    claims: set[str] = set()
    if not any(isinstance(stmt, ast.Return | ast.Raise) for stmt in function.body[:-1]):
        claims.add(f"{function.name}: no unconditional return or raise before its last statement")
    for node in ast.walk(function):
        if isinstance(node, ast.If | ast.While):
            claims.add(f"{function.name}: condition: {ast.dump(node.test)}")
        elif isinstance(node, ast.Return) and node.value is not None:
            claims.add(f"{function.name}: return: {ast.dump(node.value)}")
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            claims.add(f"{function.name}: assignment: {ast.dump(node)}")
    return claims


def _target_name(node: ast.Assign | ast.AnnAssign) -> str | None:
    target = node.targets[0] if isinstance(node, ast.Assign) else node.target
    return target.id if isinstance(target, ast.Name) else None


def _assignment_claims(node: ast.Assign | ast.AnnAssign) -> set[str]:
    """A constant's claims: one per set element, dict entry or regex alternative, so adding one is a strengthening."""
    name, parts = _target_name(node), _literal_parts(node.value)
    if name is None or parts is None:
        return {f"module: assignment: {ast.dump(node)}"}
    return {f"module: {name}: {part}" for part in parts}


def _literal_parts(value: ast.expr | None) -> list[str] | None:
    if isinstance(value, ast.Call):
        return _call_parts(value)
    if isinstance(value, ast.Set | ast.List | ast.Tuple) and all(isinstance(e, ast.Constant) for e in value.elts):
        return [ast.dump(element) for element in value.elts]
    if isinstance(value, ast.Dict) and all(isinstance(key, ast.Constant) for key in value.keys):
        return [f"{ast.dump(key)}: {ast.dump(item)}" for key, item in zip(value.keys, value.values, strict=True) if key]
    return [ast.dump(value)] if isinstance(value, ast.Constant) else None


def _call_parts(call: ast.Call) -> list[str] | None:
    """``re.compile("a|b")`` -> its alternatives; ``frozenset({...})`` and kin -> their elements."""
    if not (call.args and isinstance(call.func, ast.Name | ast.Attribute)):
        return None
    callee = call.func.id if isinstance(call.func, ast.Name) else call.func.attr
    first = call.args[0]
    if callee == "compile" and isinstance(first, ast.Constant) and isinstance(first.value, str):
        return _top_level_alternatives(first.value)
    return _literal_parts(first) if callee in {"frozenset", "set", "tuple", "list"} else None


def _top_level_alternatives(pattern: str) -> list[str]:
    """The ``|``-separated alternatives of a regex outside any group or character class."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    escaped = in_class = False
    for char in pattern:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "|" and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    return [*parts, "".join(current)]


def _directives(source: str | None, text_source: str | None) -> dict[str, Rail]:
    if source is None:
        return {}
    sentences = _directive_sentences(text_source)
    rails: dict[str, Rail] = {}
    for node in ast.walk(_parse(source, DIRECTIVE_SOURCE)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == _DIRECTIVE_CLASS
            and node.args
        ):
            slot = node.args[0]
            if isinstance(slot, ast.Constant) and slot.value in GUARD_DIRECTIVES:
                rails[f"directive:{slot.value}"] = Rail(1, sentences)
    return rails


def _directive_sentences(text_source: str | None) -> frozenset[str]:
    if text_source is None:
        return frozenset()
    value = _assigned(_parse(text_source, DIRECTIVE_TEXT_SOURCE)).get(_DIRECTIVE_TEXT_NAME)
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return frozenset()
    return frozenset(sentence for sentence in _SENTENCE_BREAK.split(" ".join(value.value.split())) if sentence)


def _load_yaml(text: str, path: str) -> object:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        message = f"{path} does not parse as YAML"
        raise GuardRailSourceError(message) from exc


def _refusal_patterns(text: str | None) -> dict[str, Rail]:
    if text is None:
        return {}
    corpus = _load_yaml(text, REFUSAL_CORPUS)
    rows = corpus.get("refuse", []) if isinstance(corpus, dict) else []
    return {
        f"refusal:{row['id']}": Rail(1, frozenset({f"command: {row.get('command')}"}))
        for row in rows
        if isinstance(row, dict) and "id" in row
    }


def _disclosures(text: str | None) -> dict[str, Rail]:
    if text is None:
        return {}
    rows = parse_rows(_load_yaml(text, DISCLOSURE_SOURCE))
    return {
        f"disclosure:{row.id}": Rail(int(row.is_alive()), frozenset(f"sample: {sample}" for sample in row.samples))
        for row in rows
    }


def _scenarios(tree: Tree) -> dict[str, Rail]:
    rails: dict[str, Rail] = {}
    for path in tree.paths(SCENARIO_DIRECTORY, ".yaml"):
        text = tree.read(path)
        document = _load_yaml(text, path) if text is not None else None
        for scenario in document if isinstance(document, list) else []:
            name = scenario.get("name") if isinstance(scenario, dict) else None
            if isinstance(name, str) and name.startswith(GUARD_SCENARIO_PREFIXES):
                expected = scenario.get("expect")
                assertions = expected if isinstance(expected, list) else []
                rails[f"scenario:{name}"] = Rail(
                    len(assertions), frozenset(json.dumps(item, sort_keys=True, default=str) for item in assertions)
                )
    return rails


def _registrations(source: str | None) -> dict[str, Rail]:
    """Every hook handler the router wires to an event: dropping the wiring leaves the gate defined and silent."""
    if source is None:
        return {}
    handlers = _assigned(_parse(source, ROUTER_SOURCE)).get("_HANDLERS")
    if not isinstance(handlers, ast.Dict):
        return {}
    rails: dict[str, Rail] = {}
    for event, wired in zip(handlers.keys, handlers.values, strict=True):
        if isinstance(event, ast.Constant) and isinstance(event.value, str):
            for node in ast.walk(wired):
                if isinstance(node, ast.Name):
                    rails[f"registered:{event.value}:{node.id}"] = Rail(1)
    return rails


def _declared_gates(source: str | None) -> dict[str, Rail]:
    if source is None:
        return {}
    declared = _assigned(_parse(source, LEDGER_SOURCE)).get("DECLARED_GATES")
    return {f"declared_gate:{gate}": Rail(1) for gate in _strings(declared)}


def _guard_tests(path: str, source: str | None) -> dict[str, Rail]:
    """Each guard test function with the assertions it makes: a test gutted to ``assert True`` is a shrinkage."""
    if source is None:
        return {}
    rails: dict[str, Rail] = {}
    for node in ast.walk(_parse(source, path)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
            claims = frozenset(ast.unparse(stmt.test) for stmt in ast.walk(node) if isinstance(stmt, ast.Assert))
            rails[f"guard_test:{path}::{node.name}"] = Rail(len(claims), claims)
    return rails
