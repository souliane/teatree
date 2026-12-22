"""Every free-text CLI option reads ``-`` as standard input through ``teatree.utils.stdin_text``.

A long text reaches a command run in a pod only through standard input, so an option that
skips the helper stores or posts the bare ``-``.
"""

import ast
from collections.abc import Iterator

from teatree.utils.stdin_text import TEXT_SHORT_FLAGS
from tests.conformance._src_tree import every_src_module

HELPER = "text_or_stdin"
HOME = "teatree/utils/stdin_text.py"
FREE_TEXT_OPTIONS = frozenset({"body", "reason", "description", "note", "message", "text"})
FREE_TEXT_FLAGS = frozenset(f"--{name}" for name in FREE_TEXT_OPTIONS)
TYPER_DECLARATIONS = frozenset({"Option", "Argument"})

#: Covered by name, but not free text.
NOT_FREE_TEXT = {
    ("teatree/ops/management/commands/asks.py", "ack", "message"): "a Slack message timestamp",
    ("teatree/ops/management/commands/asks.py", "withdraw", "message"): "a Slack message timestamp",
    ("teatree/ops/management/commands/asks.py", "flag", "message"): "a Slack message timestamp",
    ("teatree/ops/management/commands/asks.py", "wait", "message"): "a Slack message timestamp",
    ("teatree/ops/management/commands/scorecard.py", "annotate", "message"): "a Slack message timestamp",
    ("teatree/core/management/commands/_note_commands.py", "close", "reason"): "completed or not_planned",
}

#: A wrapper that hands the value on unread to the management command that routes it.
FORWARDED = {
    ("teatree/cli/loop/preset.py", "use_command", "reason"): ("teatree/core/management/commands/loop_preset.py", "use"),
    ("teatree/cli/loop/preset.py", "create_command", "description"): (
        "teatree/core/management/commands/loop_preset.py",
        "create",
    ),
    ("teatree/cli/loop/preset.py", "edit_command", "description"): (
        "teatree/core/management/commands/loop_preset.py",
        "edit",
    ),
    ("teatree/cli/loop/state.py", "override_command", "reason"): (
        "teatree/core/management/commands/loop_state.py",
        "override",
    ),
    ("teatree/cli/directive.py", "capture_command", "text"): (
        "teatree/core/management/commands/directive.py",
        "capture",
    ),
}

#: Readers of standard input that take no ``-`` value: a pipe, a prompt or a hook payload.
OTHER_STDIN_READERS = {
    "teatree/owner_asks/flush.py": "the outbox, from a file or the pipe",
    "teatree/core/management/commands/config_setting.py": "the settings document, from a file or the pipe",
    "teatree/core/management/commands/secrets.py": "a secret value, from a prompt or the pipe",
    "teatree/ops/management/commands/factory_secrets.py": "a secret value, from the pipe",
    "teatree/ops/management/commands/events.py": "a signing token, from the pipe",
    "teatree/cli/tools.py": "a hook payload and a bounded gate-escape scope",
    "teatree/cli/comment_density_tools.py": "a diff, from the pipe when no file or ref is named",
}


def _typer_names(tree: ast.Module) -> frozenset[str]:
    aliases = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "typer"
        for alias in node.names
        if alias.name in TYPER_DECLARATIONS
    }
    return frozenset(aliases | TYPER_DECLARATIONS)


def _typer_call(node: ast.AST | None, names: frozenset[str]) -> ast.Call | None:
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in TYPER_DECLARATIONS:
        return node
    return node if isinstance(func, ast.Name) and func.id in names else None


def _annotated_typer(
    annotation: ast.AST | None, aliases: dict[str, ast.Call], names: frozenset[str]
) -> ast.Call | None:
    if isinstance(annotation, ast.Name):
        return aliases.get(annotation.id)
    if not (isinstance(annotation, ast.Subscript) and getattr(annotation.value, "id", "") == "Annotated"):
        return None
    metadata = annotation.slice.elts[1:] if isinstance(annotation.slice, ast.Tuple) else []
    return next((call for item in metadata if (call := _typer_call(item, names))), None)


def _aliases(tree: ast.Module, names: frozenset[str]) -> dict[str, ast.Call]:
    return {
        target.id: call
        for node in tree.body
        if isinstance(node, ast.Assign) and (call := _annotated_typer(node.value, {}, names))
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _flags(call: ast.Call | None) -> frozenset[str]:
    if call is None:
        return frozenset()
    return frozenset(arg.value for arg in call.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str))


def _covered(name: str, call: ast.Call | None) -> bool:
    return name in FREE_TEXT_OPTIONS or bool(_flags(call) & FREE_TEXT_FLAGS)


def _plain_text(annotation: ast.AST | None) -> bool:
    return annotation is None or ast.unparse(annotation) in {"str", "str | None"}


def _is_command(fn: ast.FunctionDef | ast.AsyncFunctionDef, registered: frozenset[str]) -> bool:
    def _named_command(node: ast.AST) -> bool:
        target = node.func if isinstance(node, ast.Call) else node
        return getattr(target, "attr", getattr(target, "id", "")) == "command"

    return fn.name in registered or any(_named_command(decorator) for decorator in fn.decorator_list)


def _registered_commands(tree: ast.Module) -> frozenset[str]:
    return frozenset(
        arg.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Call)
        and getattr(node.func.func, "attr", "") == "command"
        for arg in node.args
        if isinstance(arg, ast.Name)
    )


def _parameters(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[tuple[ast.arg, ast.AST | None]]:
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    yield from zip(positional, defaults, strict=True)
    yield from zip(args.kwonlyargs, args.kw_defaults, strict=True)


def _routed(scope: ast.AST, option: str, *, as_field: bool) -> bool:
    for call in ast.walk(scope):
        func = getattr(call, "func", None)
        if not (isinstance(call, ast.Call) and getattr(func, "id", getattr(func, "attr", "")) == HELPER):
            continue
        for node in ast.walk(ast.Tuple(elts=list(call.args), ctx=ast.Load())):
            if as_field and isinstance(node, ast.Attribute) and node.attr == option:
                return True
            if not as_field and isinstance(node, ast.Name) and node.id == option:
                return True
    return False


def _class_routes(cls: ast.ClassDef, option: str, classes: dict[str, ast.ClassDef]) -> bool:
    bases = [classes[base.id] for base in cls.bases if isinstance(base, ast.Name) and base.id in classes]
    return _routed(cls, option, as_field=True) or any(_class_routes(base, option, classes) for base in bases)


def declarations(tree: ast.Module) -> list[tuple[str, str, bool, frozenset[str]]]:
    """``(owner, parameter, routed, flags)`` for every free-text parameter a command takes."""
    names = _typer_names(tree)
    aliases = _aliases(tree, names)
    registered = _registered_commands(tree)
    classes = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    found: list[tuple[str, str, bool, frozenset[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            command = _is_command(node, registered)
            for arg, default in _parameters(node):
                call = _annotated_typer(arg.annotation, aliases, names) or _typer_call(default, names)
                if (call is not None or (command and _plain_text(arg.annotation))) and _covered(arg.arg, call):
                    found.append((node.name, arg.arg, _routed(node, arg.arg, as_field=False), _flags(call)))
        elif isinstance(node, ast.ClassDef):
            for field in node.body:
                if not (isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name)):
                    continue
                call = _annotated_typer(field.annotation, aliases, names) or _typer_call(field.value, names)
                if call is not None and _covered(field.target.id, call):
                    routed = _class_routes(node, field.target.id, classes)
                    found.append((node.name, field.target.id, routed, _flags(call)))
    return found


def stdin_reads(tree: ast.Module) -> list[int]:
    def _is_sys_stdin(node: ast.AST) -> bool:
        while isinstance(node, ast.Attribute) and node.attr == "buffer":
            node = node.value
        return isinstance(node, ast.Attribute) and node.attr == "stdin" and getattr(node.value, "id", "") == "sys"

    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("read")
        and _is_sys_stdin(node.func.value)
    ]


def stdin_constants(tree: ast.Module) -> list[str]:
    return [
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        and isinstance(node.value, ast.Constant)
        and node.value.value == "-"
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and "STDIN" in target.id.upper()
    ]


def _modules() -> Iterator[tuple[str, ast.Module]]:
    return ((module, tree) for module, tree in every_src_module() if module != HOME)


def _all_declarations() -> dict[tuple[str, str, str], tuple[bool, frozenset[str]]]:
    return {
        (module, owner, option): (routed, flags)
        for module, tree in _modules()
        for owner, option, routed, flags in declarations(tree)
    }


class TestFreeTextOptionsReadStdin:
    def test_every_free_text_option_and_only_those_go_through_the_helper(self) -> None:
        found = _all_declarations()
        unrouted = sorted(
            f"{module}:{owner}:{option}"
            for (module, owner, option), (routed, _) in found.items()
            if not routed and (module, owner, option) not in NOT_FREE_TEXT.keys() | FORWARDED.keys()
        )
        assert unrouted == []
        assert {key: found.get(key, (None,))[0] for key in NOT_FREE_TEXT} == dict.fromkeys(NOT_FREE_TEXT, False)

    def test_the_scan_sees_every_command_surface(self) -> None:
        found = _all_declarations()
        assert len(found) >= 65
        assert {
            ("teatree/cli/review/commands.py", "post_comment", "body"),
            ("teatree/cli/review/commands.py", "post_comment", "note"),
            ("teatree/core/management/commands/directive.py", "capture", "text"),
            ("teatree/core/management/commands/pr.py", "post_test_plan", "body"),
            ("teatree/cli/notion_support.py", "TextInput", "text"),
        } <= found.keys()

    def test_a_wrapper_forwards_to_a_command_that_routes(self) -> None:
        found = _all_declarations()
        targets = {key: found.get((*target, key[2]), (None,))[0] for key, target in FORWARDED.items()}
        assert targets == dict.fromkeys(FORWARDED, True)
        assert {key: found.get(key, (None,))[0] for key in FORWARDED} == dict.fromkeys(FORWARDED, False)

    def test_short_text_flags_are_the_table_the_hook_reads(self) -> None:
        declared = {flag for _, flags in _all_declarations().values() for flag in flags if len(flag) == 2}
        assert declared == TEXT_SHORT_FLAGS

    def test_standard_input_is_read_only_in_its_home(self) -> None:
        readers = sorted(f"{module}:{line}" for module, tree in _modules() for line in stdin_reads(tree))
        assert [reader for reader in readers if reader.rsplit(":", 1)[0] not in OTHER_STDIN_READERS] == []
        assert {reader.rsplit(":", 1)[0] for reader in readers} == OTHER_STDIN_READERS.keys()

    def test_the_dash_is_spelled_once(self) -> None:
        assert [f"{module}:{name}" for module, tree in _modules() for name in stdin_constants(tree)] == []


class TestScannerCatchesAMiss:
    def test_every_declaration_shape_is_seen(self) -> None:
        tree = ast.parse(
            "from typer import Option as Opt\n"
            "Reason = Annotated[str, typer.Option()]\n"
            "def record(body: Annotated[str, Option()] = '', note: str = typer.Option(''), *, reason: Reason = ''):\n"
            "    body = text_or_stdin(body)\n"
            "def renamed(content: str = Opt('', '--body')): ...\n"
            "@app.command('capture')\n"
            "def capture(text: str): ...\n"
            "def plain(text: str): ...\n"
            "@command()\n"
            "def append(body: BodyInput): ...\n"
            "class Text:\n"
            "    text: Annotated[str, typer.Argument()] = ''\n"
        )
        assert [(owner, option, routed) for owner, option, routed, _ in declarations(tree)] == [
            ("record", "body", True),
            ("record", "note", False),
            ("record", "reason", False),
            ("renamed", "content", False),
            ("capture", "text", False),
            ("Text", "text", False),
        ]

    def test_a_second_reader_and_constant_are_reported(self) -> None:
        tree = ast.parse(
            "STDIN = '-'\ndef post(body):\n    return sys.stdin.read() if body.strip() == STDIN else body\n"
        )
        assert (stdin_reads(tree), stdin_constants(tree)) == ([3], ["STDIN"])
