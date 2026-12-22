"""A strict reading of a GraphQL document: its operations and, for a write, its one root field, or a refusal.

Only what a write check needs is read; anything this reader does not prove (an unknown character, an unbalanced
bracket, a fragment) is refused rather than guessed.
"""

import re
from dataclasses import dataclass
from typing import Final, NoReturn

_TOKEN: Final = re.compile(
    r"(?P<skip>[\s,﻿]+|#[^\n\r]*)"
    r'|(?P<block>"""(?:\\"""|[^"]|"(?!""))*""")'
    r'|(?P<string>"(?:\\.|[^"\\\n\r])*")'
    r"|(?P<spread>\.\.\.)"
    r"|(?P<name>[_A-Za-z][_0-9A-Za-z]*)"
    r"|(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"|(?P<punct>[!$&()\[\]{}:=@|])"
)
_OPEN: Final = {"(": ")", "[": "]", "{": "}"}
_OPERATIONS: Final = frozenset({"query", "mutation", "subscription"})


class GraphqlRefusalError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Token:
    kind: str
    text: str


def tokens(document: str) -> list[Token]:
    found: list[Token] = []
    position = 0
    while position < len(document):
        match = _TOKEN.match(document, position)
        if match is None:
            msg = f"the GraphQL document has a character this reader does not know at {position}"
            raise GraphqlRefusalError(msg)
        position = match.end()
        kind = match.lastgroup or ""
        if kind != "skip":
            found.append(Token("string" if kind == "block" else kind, match.group()))
    return found


def _balanced_end(found: list[Token], start: int) -> int:
    """The index after the bracket that closes the one at *start*."""
    stack: list[str] = []
    for index in range(start, len(found)):
        text = found[index].text if found[index].kind == "punct" else ""
        if text in _OPEN:
            stack.append(_OPEN[text])
        elif text in _OPEN.values():
            if not stack or stack.pop() != text:
                break
            if not stack:
                return index + 1
    msg = "the GraphQL document has an unbalanced bracket"
    raise GraphqlRefusalError(msg)


def _selection_start(found: list[Token], index: int) -> int:
    """The index of the ``{`` that opens the selection of the definition whose keyword is at *index*."""
    index += 1
    while index < len(found) and found[index].text != "{":
        index = _balanced_end(found, index) if found[index].text in {"(", "["} else index + 1
    if index == len(found):
        msg = "a GraphQL definition has no selection"
        raise GraphqlRefusalError(msg)
    return index


def operation_types(document: str) -> list[str]:
    """The type of each top-level definition; ``fragment`` counts as one, and an anonymous ``{`` is a query."""
    return _operation_types(tokens(document))


def _operation_types(found: list[Token]) -> list[str]:
    kinds, index = [], 0
    while index < len(found):
        token = found[index]
        if token.kind == "punct" and token.text == "{":
            kinds.append("query")
        elif token.kind == "name" and token.text in {*_OPERATIONS, "fragment"}:
            kinds.append(token.text)
            index = _selection_start(found, index)
        else:
            msg = f"the GraphQL document starts a definition with {token.text!r}"
            raise GraphqlRefusalError(msg)
        index = _balanced_end(found, index)
    return kinds


def _refuse(reason: str) -> NoReturn:
    msg = f"a GraphQL write {reason}"
    raise GraphqlRefusalError(msg)


def _check_shape(found: list[Token]) -> None:
    names = [token.text for token in found if token.kind == "name"]
    if any(token.kind == "spread" for token in found) or "fragment" in names:
        _refuse("may carry no fragment")
    if any(name.startswith("__") for name in names):
        _refuse("may name no introspection field")
    if _operation_types(found) != ["mutation"]:
        _refuse("carries exactly one operation, a mutation")


def _root_bounds(found: list[Token], at: int) -> tuple[int, int]:
    args_end = at
    for opener in ("(", "{"):
        if at < len(found) and found[at].text == ":":
            _refuse("may give its root field no alias")
        if at < len(found) and found[at].text == "@":
            _refuse("may carry no directive")
        if at < len(found) and found[at].text == opener:
            at = _balanced_end(found, at)
        if opener == "(":
            args_end = at
    return args_end, at


def single_mutation(document: str) -> tuple[str, tuple[str, ...]]:
    """The root name and argument tokens of one unambiguous mutation."""
    found = tokens(document)
    _check_shape(found)
    index = _selection_start(found, 0)
    if any(token.text == "@" for token in found[:index]):
        _refuse("may carry no directive on its operation")
    root = found[index + 1] if index + 1 < len(found) else Token("", "")
    if root.kind != "name":
        _refuse("opens its mutation with something other than a field name")
    args_start = index + 2
    args_end, end = _root_bounds(found, args_start)
    if end < len(found) and found[end].text == "@":
        _refuse("may carry no directive")
    if end != len(found) - 1 or found[end].text != "}":
        _refuse("carries exactly one root field")
    return root.text, tuple(token.text for token in found[args_start:args_end])
