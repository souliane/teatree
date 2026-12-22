import ast


def _regex_patterns(tree: ast.AST) -> set[int]:
    """The ids of the string constants handed to ``re.compile``: a pattern matches refs, it sends nothing."""
    return {
        id(argument)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "compile"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        for argument in node.args[:1]
    }


def _route_templates(tree: ast.AST) -> set[int]:
    """The ids of the nodes inside a ``Route(...)`` row: the write guard matches a send against it; it sends nothing."""
    return {
        id(node)
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "Route"
        for node in ast.walk(call)
    }


def builds_a_merge_path(source: str, *, outside_routes: bool = False) -> bool:
    """Whether *source* spells a forge path ending in ``/merge``, the endpoint a merge is sent to."""
    tree = ast.parse(source)
    patterns = _regex_patterns(tree) | (_route_templates(tree) if outside_routes else set())
    for node in ast.walk(tree):
        if id(node) in patterns:
            continue
        tail = node.values[-1] if isinstance(node, ast.JoinedStr) and node.values else node
        if isinstance(tail, ast.Constant) and isinstance(tail.value, str) and tail.value.endswith("/merge"):
            return True
    return False
