"""A builder of admin messages never names a ticket, task, issue or merge request by its bare number.

The admin message rules refuse ``ticket 10``, ``!330`` and ``widget#12`` unless a title follows in brackets, so a
builder that formats one bare has its message refused every time it sends. The scan follows the text of every egress
call back to the f-strings that build it, through local names and helpers of the same module, and reads every f-string
of the owner-message package. A text a helper of another module builds is not followed.
"""

import ast
import re
from collections.abc import Iterator

from tests.conformance._src_tree import every_src_module

_EGRESS = frozenset({"notify_user", "notify_user_outcome", "notify_with_fallback"})
_EGRESS_KEYWORDS = frozenset({"text", "idempotency_key"})
#: The homes that name a ticket or merge request by its title, so the refs handed to them are never shown bare.
_TITLED_RENDERERS = frozenset({"render_ref", "merge_request_link", "merge_request_subject", "ticket_named"})
_OWNER_MESSAGES = "teatree/core/owner_dm/"
_TICKET_NAMES = "teatree/core/models/owner_card_subject.py"
_NUMBER_FOLLOWS = re.compile(r"(?:\b(?:tickets?|issues?|tasks?)\s+|(?<!<)[#!])$", re.IGNORECASE)
_TITLE_FOLLOWS = re.compile(r"\s*\(")

type Scope = ast.FunctionDef | ast.AsyncFunctionDef


def _names_a_bare_number(node: ast.JoinedStr) -> bool:
    parts = node.values
    for index, part in enumerate(parts[:-1]):
        if not (isinstance(part, ast.Constant) and _NUMBER_FOLLOWS.search(str(part.value))):
            continue
        if not isinstance(parts[index + 1], ast.FormattedValue):
            continue
        after = parts[index + 2] if index + 2 < len(parts) else None
        if not (isinstance(after, ast.Constant) and _TITLE_FOLLOWS.match(str(after.value))):
            return True
    return False


def _called(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _sent_text(call: ast.Call) -> ast.expr | None:
    if _called(call) not in _EGRESS and not _EGRESS_KEYWORDS.issubset(keyword.arg for keyword in call.keywords):
        return None
    sent = next((keyword.value for keyword in call.keywords if keyword.arg == "text"), None)
    return sent or (call.args[0] if call.args else None)


def _assigned(scope: Scope) -> dict[str, list[ast.expr]]:
    found: dict[str, list[ast.expr]] = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr) and isinstance(node.target, ast.Name):
            found.setdefault(node.target.id, []).extend([node.value] if node.value is not None else [])
    return found


def _built_from(
    text: ast.expr, scope: Scope, functions: dict[str, Scope], seen: set[object]
) -> Iterator[ast.JoinedStr]:
    assigned = _assigned(scope)
    pending: list[ast.AST] = [text]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Call) and _called(node) in _TITLED_RENDERERS:
            continue
        if isinstance(node, ast.JoinedStr):
            yield node
        if isinstance(node, ast.Name) and (scope, node.id) not in seen:
            seen.add((scope, node.id))
            pending.extend(assigned.get(node.id, ()))
        if isinstance(node, ast.Call) and (helper := functions.get(_called(node))) is not None and helper not in seen:
            seen.add(helper)
            for returned in ast.walk(helper):
                if isinstance(returned, ast.Return) and returned.value is not None:
                    yield from _built_from(returned.value, helper, functions, seen)
        pending.extend(ast.iter_child_nodes(node))


def _bare_numbers(path: str, tree: ast.Module) -> list[str]:
    scopes = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    functions = {scope.name: scope for scope in scopes}
    built = (
        [node for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)] if path.startswith(_OWNER_MESSAGES) else []
    )
    for scope in scopes:
        for call in ast.walk(scope):
            if isinstance(call, ast.Call) and (text := _sent_text(call)) is not None:
                built.extend(_built_from(text, scope, functions, set()))
    return list(dict.fromkeys(ast.unparse(node) for node in built if _names_a_bare_number(node)))


def test_no_admin_message_builder_names_work_by_its_bare_number() -> None:
    offenders = {path: found for path, tree in every_src_module() if (found := _bare_numbers(path, tree))}

    assert offenders == {}


def _links_a_ticket_subject(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "link"
        and isinstance(node.func.value, ast.Call)
        and _called(node.func.value) == "ticket_subject"
        for node in ast.walk(tree)
    )


def test_a_sentence_names_a_ticket_only_through_its_one_prose_form() -> None:
    """A ticket with no forge link has no link to show, so ``ticket_named`` gives it its title, never its number."""
    offenders = [path for path, tree in every_src_module() if path != _TICKET_NAMES and _links_a_ticket_subject(tree)]

    assert offenders == []


_PLANTED = """
def builds(ticket, title, slug, number, channel, team, task_count):
    notify_user(f"Ticket {ticket.pk} remains occupied", kind=k)
    notify_user(f"Merged !{number}", kind=k)
    label = f"{slug}#{number}"
    notify_with_fallback(f"Refused {label}", kind=k, idempotency_key=f"sweep:{slug}#{number}")
    notify(text=_aged(number), idempotency_key=f"aged:{slug}!{number}")
    notify_user(f"ticket {ticket.pk} ({title}) waits in <#{channel}> for <!subteam^{team}>", kind=k)
    notify_user(f"{task_count} tasks wait", kind=k)
    notify_user(render_ref(f"#{number}", title=title), kind=k)


def _aged(number):
    return f"task {number} is stuck"
"""


def test_the_scan_follows_the_sent_text_and_sees_each_bare_number_shape() -> None:
    found = _bare_numbers("teatree/x.py", ast.parse(_PLANTED))

    assert sorted(found) == sorted(
        [
            "f'Ticket {ticket.pk} remains occupied'",
            "f'Merged !{number}'",
            "f'{slug}#{number}'",
            "f'task {number} is stuck'",
        ]
    )
