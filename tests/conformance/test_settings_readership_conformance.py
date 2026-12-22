"""Every uppercase settings declaration must have a non-test read expression."""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

_ROOT = Path(__file__).parents[2]
_DECLARATIONS = _ROOT / "src/teatree/seam_default/overlay_settings.py"
_SOURCE_ROOTS = (
    _ROOT / "src",
    _ROOT / "scripts",
    _ROOT / "scripts",
    _ROOT / "src",
    _ROOT / "hooks",
    _ROOT / "scripts",
)
_SECRET_READERS = {"read_factory_secret", "read_factory_secret_or_default", "_read_secret", "resolve_pass_key"}


def _callee_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return expr.id if isinstance(expr, ast.Name) else ""


def _uppercase_declarations() -> set[str]:
    tree = ast.parse(_DECLARATIONS.read_text(encoding="utf-8"))
    keys: set[str] = set()
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        for target in targets:
            keys.update(name.id for name in ast.walk(target) if isinstance(name, ast.Name) and name.id.isupper())
    return keys


def _source_files():
    for root in _SOURCE_ROOTS:
        for path in python_files(root):
            if path != _DECLARATIONS and "tests" not in path.parts and "migrations" not in path.parts:
                yield path


def _credential_key(value: object, keys: set[str]) -> set[str]:
    key = f"{value.upper()}_PASS_KEY" if isinstance(value, str) else ""
    return {key} if key in keys else set()


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "text"`` bindings, so ``getattr(module, NAME)`` reads the declaration it names."""
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _getattr_reads(node: ast.Call, keys: set[str], by_lower: dict[str, str], constants: dict[str, str]) -> set[str]:
    name_arg = node.args[1]
    if isinstance(name_arg, ast.Constant):
        return {by_lower[name_arg.value]} if name_arg.value in by_lower else set()
    if isinstance(name_arg, ast.Name) and constants.get(name_arg.id) in keys:
        return {constants[name_arg.id]}
    if isinstance(name_arg, ast.Name) and constants.get(name_arg.id) in by_lower:
        return {by_lower[constants[name_arg.id]]}
    return set()


def _node_reads(
    node: ast.AST,
    keys: set[str],
    by_lower: dict[str, str],
    constants: dict[str, str],
    *,
    has_secret_reader: bool,
) -> set[str]:
    if isinstance(node, ast.ImportFrom) and node.module == "teatree.seam_default.overlay_settings":
        return {alias.name for alias in node.names if alias.name in keys}
    if isinstance(node, ast.Attribute):
        direct = (
            {node.attr}
            if node.attr in keys and isinstance(node.value, ast.Name) and node.value.id == "overlay_settings"
            else set()
        )
        lowered = {by_lower[node.attr]} if node.attr in by_lower else set()
        return direct | lowered
    if isinstance(node, ast.Call):
        name = _callee_name(node.func)
        if name == "getattr" and len(node.args) > 1:
            return _getattr_reads(node, keys, by_lower, constants)
        if name in _SECRET_READERS and node.args and isinstance(node.args[0], ast.Constant):
            return _credential_key(node.args[0].value, keys)
    if isinstance(node, ast.Constant) and has_secret_reader:
        # A credential route can live in a table, then reach the resolver through a variable.
        return _credential_key(node.value, keys)
    return set()


def _read_sites(keys: set[str]) -> dict[str, set[Path]]:
    """Collect attribute/import and credential-route reads; declarations and prose do not count."""
    by_lower = {key.lower(): key for key in keys}
    sites: dict[str, set[Path]] = {key: set() for key in keys}
    for path in _source_files():
        tree = parsed_file(path)
        constants = _module_string_constants(tree)
        nodes = tuple(walk_nodes(tree))
        has_secret_reader = any(
            isinstance(node, ast.Call) and _callee_name(node.func) in _SECRET_READERS for node in nodes
        )
        for node in nodes:
            for key in _node_reads(node, keys, by_lower, constants, has_secret_reader=has_secret_reader):
                sites[key].add(path)
    return sites


def test_every_uppercase_overlay_declaration_has_a_non_test_read_site() -> None:
    keys = _uppercase_declarations()
    assert len(keys) >= 50
    unread = {key for key, paths in _read_sites(keys).items() if not paths}
    assert not unread, sorted(unread)


def test_a_getattr_through_a_module_constant_counts_as_a_read() -> None:
    tree = ast.parse('NAME = "PLANTED_KEY"\n\ndef read(module):\n    return getattr(module, NAME, ())\n')
    constants = _module_string_constants(tree)
    reads = set().union(
        *(_node_reads(node, {"PLANTED_KEY"}, {}, constants, has_secret_reader=False) for node in walk_nodes(tree))
    )
    assert reads == {"PLANTED_KEY"}


def test_a_getattr_on_the_config_through_a_lowercase_module_constant_counts_as_a_read() -> None:
    tree = ast.parse('NAME = "planted_key"\n\ndef read(config):\n    return getattr(config, NAME, ())\n')
    constants = _module_string_constants(tree)
    reads = set().union(
        *(
            _node_reads(node, {"PLANTED_KEY"}, {"planted_key": "PLANTED_KEY"}, constants, has_secret_reader=False)
            for node in walk_nodes(tree)
        )
    )
    assert reads == {"PLANTED_KEY"}


def test_a_planted_uppercase_overlay_declaration_is_caught() -> None:
    planted = "A_PLANTED_OVERLAY_SETTING_WITH_NO_READER"
    unread = {key for key, paths in _read_sites(_uppercase_declarations() | {planted}).items() if not paths}
    assert unread == {planted}
