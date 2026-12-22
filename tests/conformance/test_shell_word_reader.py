import ast

from teatree.hooks._shell_lexer import OPERATOR_CHARS, WORD_BREAKS
from tests._ci_workflows import tracked_files
from tests._factory_owned import REPO_ROOT
from tests.conformance._src_tree import iter_all_parsed_modules, parsed_file

_EXISTING_CALLS = {
    (
        "src/teatree/core/management/commands/_e2e_runners.py",
        "_suite_pytest_args",
        "shlex.split(e2e_config.get('pytest_args', ''))",
    ),
    ("scripts/ci/regenerate_docs.py", "hook_command", "shlex.split(hook['entry'])"),
}


def _reader_calls(path: str, tree: ast.Module) -> list[tuple[str, str, str]]:
    names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "shlex"
    }
    imports = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "shlex"
        for alias in node.names
        if alias.name in {"split", "shlex", "*"}
    }
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        direct = isinstance(func, ast.Name) and func.id in imports
        member = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in names
        if not (direct or (member and func.attr in {"shlex", "split"})):
            continue
        parent = parents.get(node)
        while parent and not isinstance(parent, ast.FunctionDef):
            parent = parents.get(parent)
        calls.append((path, parent.name if parent else "", ast.unparse(node)))
    return calls


def test_shell_words_are_split_in_the_lexer() -> None:
    calls = [
        call
        for relative in tracked_files(REPO_ROOT)
        if relative.endswith(".py") and not relative.startswith("tests/")
        if "shlex" in (path := REPO_ROOT / relative).read_text(encoding="utf-8")
        for call in _reader_calls(relative, parsed_file(path))
    ]
    assert sorted(calls) == sorted(_EXISTING_CALLS)


def test_the_command_screens_share_the_word_reader() -> None:
    for module, name in {
        "agents/heredoc_text": "read_shell",
        "quality/full_suite_invocation": "tokenize",
        "session_guard/shell_segments": "read_shell",
        "agents/coordinator_shell": "WordReader",
        "agents/coordinator_commands": "read_shell",
        "hooks/forge_subcommand": "read_shell",
        "agents/coordinator_credential_reads": "tokenize",
    }.items():
        tree = parsed_file(REPO_ROOT / "src" / "teatree" / f"{module}.py")
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "teatree.hooks._shell_lexer"
            and any(alias.name == name for alias in node.names)
            for node in tree.body
        )
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
            for node in ast.walk(tree)
        )
        splits = [
            ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "split"
            and not node.args
            and not node.keywords
        ]
        assert splits == [], module


def test_the_command_skeleton_and_document_consumers_use_the_shared_shell_input() -> None:
    for path, function, method in (
        ("hooks/scripts/mr_cli_fields.py", "strip_quoted_and_heredoc", "command_skeleton"),
        ("src/teatree/hooks/_body_file_resolution.py", "body_documents", "document_commands"),
        ("src/teatree/agents/heredoc_text.py", "here_documents", "document_commands"),
        ("src/teatree/core/gates/shell_payloads.py", "here_strings", "here_string_operands"),
        ("src/teatree/hooks/write_targets.py", "_interpreter_bodies", "here_string_operands"),
        ("src/teatree/core/gates/shell_payloads.py", "heredoc_scripts", "document_commands"),
        ("hooks/scripts/foreign_branch_push_shell.py", "_flatten", "document_commands"),
        ("hooks/scripts/orchestration_boundary_signals.py", "_scan_command", "document_commands"),
    ):
        tree = parsed_file(REPO_ROOT / path)
        reader = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == method
            for node in ast.walk(reader)
        ), path


def test_the_eval_projection_uses_shared_command_words() -> None:
    tree = parsed_file(REPO_ROOT / "src/teatree/eval/command_span.py")
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "teatree.hooks._shell_lexer"
        and any(alias.name == "read_shell" for alias in node.names)
        for node in tree.body
    )
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    for name in ("_command_words_before_quote", "_stage_command_word"):
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "read_shell"
            for node in ast.walk(functions[name])
        ), name
    assert not {"_resolve_word", "_raw_simple_command_words", "_stage_tokens", "_stage_words"} & functions.keys()


_LEXER = "src/teatree/hooks/_shell_lexer.py"
#: Readers that still split shell text on their own: the set may only shrink as each is folded into the lexer.
_OWN_SPLITTERS = frozenset({"hooks/scripts/raw_issue_write_guard.py"})


def _operator_spellings(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and frozenset(node.value) in {OPERATOR_CHARS, WORD_BREAKS}
    ]


def test_the_operator_characters_are_spelled_in_the_lexer_and_the_known_own_splitters_only() -> None:
    spelling = {
        path.relative_to(REPO_ROOT).as_posix()
        for top in ("src", "hooks", "scripts")
        for path, tree in iter_all_parsed_modules(REPO_ROOT / top)
        if _operator_spellings(tree)
    }

    assert spelling == {_LEXER, *_OWN_SPLITTERS}


def test_the_operator_pin_sees_a_second_spelling() -> None:
    assert sorted(_operator_spellings(ast.parse('ENDS = frozenset(";|&()<>")\nBREAKS = " \\t\\n;&|()<>"\n'))) == [1, 2]
