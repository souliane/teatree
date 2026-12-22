"""Count static Django manager references and cursor calls."""

import ast

_CONNECTIONS = ("connection", "connections")


def _reference(node: ast.expr) -> str:
    match node:
        case ast.Name(id=name):
            return name
        case ast.Attribute(value=value, attr=attr):
            return f"{_reference(value)}.{attr}"
        case ast.Subscript(value=value):
            return _reference(value)
        case _:
            return ""


def _connection_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=aliases):
                for alias in aliases:
                    if alias.name == "django.db":
                        names.update(f"{alias.asname or alias.name}.{name}" for name in _CONNECTIONS)
            case ast.ImportFrom(module="django.db", level=0, names=aliases):
                names.update(alias.asname or alias.name for alias in aliases if alias.name in _CONNECTIONS)
            case ast.ImportFrom(module="django", level=0, names=aliases):
                for alias in aliases:
                    if alias.name == "db":
                        names.update(f"{alias.asname or alias.name}.{name}" for name in _CONNECTIONS)
    return names


def direct_db_uses(tree: ast.Module) -> int:
    connections = _connection_names(tree)
    count = 0
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(value=value, attr="objects", ctx=ast.Load()):
                count += _reference(value).rsplit(".", 1)[-1][:1].isupper()
            case ast.Call(func=ast.Attribute(value=value, attr="cursor")):
                count += _reference(value) in connections
    return count
