"""Each concept the shell screens share has one home: a second definition anywhere in the tree turns this red."""

import ast

import pytest

from teatree.agents.shell_tokens import RESERVED_WORDS, WRAPPING_WORDS
from teatree.agents.shell_wrapper import WRAPPERS
from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import every_src_module, walk_nodes

AGENTS = SRC_ROOT / "agents"
_PACKAGE = "teatree/"
HOMES = {
    "credential_danger": AGENTS / "credential_verdict.py",
    "credential_verdict": AGENTS / "credential_verdict.py",
    "crosses_credentials": AGENTS / "coordinator_limit_rules.py",
    "prints_the_environment": AGENTS / "coordinator_limit_rules.py",
    "text_heredoc_call": AGENTS / "heredoc_text.py",
    "here_documents": AGENTS / "heredoc_text.py",
    "directories": AGENTS / "command_walk.py",
    "walk": AGENTS / "command_walk.py",
    "held_quote": AGENTS / "command_walk.py",
    "cd_target": AGENTS / "coordinator_shell.py",
    "bare_move": AGENTS / "coordinator_shell.py",
    "is_literal_path": AGENTS / "coordinator_shell.py",
    "redirect_targets": AGENTS / "coordinator_commands.py",
    "shell_tokens": SRC_ROOT / "hooks" / "_shell_lexer.py",
    "without_comments": SRC_ROOT / "hooks" / "_shell_lexer.py",
    "backstop_line": SRC_ROOT / "session_guard" / "shell_changes.py",
    "abbreviates_no_verify": SRC_ROOT / "utils" / "git_containment" / "argv.py",
    "relayed_command": AGENTS / "shell_wrapper.py",
    "same_admin": SRC_ROOT / "core" / "models" / "asker.py",
    "asker_stamp": SRC_ROOT / "core" / "models" / "asker.py",
    "without_reserved_words": AGENTS / "shell_tokens.py",
    "compound_tails": AGENTS / "shell_tokens.py",
    "substitutions": AGENTS / "shell_tokens.py",
    "may_substitute": AGENTS / "shell_tokens.py",
    "uses_control_flow": AGENTS / "shell_tokens.py",
    "without_shell_reading_names": AGENTS / "coordinator_shell.py",
    "read_texts": AGENTS / "coordinator_commands.py",
    "reads_stdin_script": AGENTS / "shell_wrapper.py",
    "may_set_cdpath": AGENTS / "coordinator_shell.py",
    "in_git_directory": AGENTS / "git_places.py",
    "in_hooks": AGENTS / "git_places.py",
    "hook_directories": AGENTS / "git_places.py",
    "is_hook_place": AGENTS / "git_places.py",
    "reaches": AGENTS / "git_places.py",
    "is_tracked_file": AGENTS / "own_files.py",
    "kept_in_place": AGENTS / "own_files.py",
    "part_writes_nothing": AGENTS / "coordinator_credential_reads.py",
    "named_changes": SRC_ROOT / "session_guard" / "file_changes.py",
    "run_time_hook_word": SRC_ROOT / "utils" / "git_containment" / "argv.py",
}
CONSTANTS = {
    "WRAPPING_WORDS": AGENTS / "shell_tokens.py",
    "SHELL_READING_NAMES": AGENTS / "coordinator_shell.py",
    "RESERVED_WORDS": AGENTS / "shell_tokens.py",
    "REPEATING_WORDS": AGENTS / "shell_tokens.py",
    "GIT_HOOK_PLACE": AGENTS / "git_places.py",
    "FILE_CHANGERS": SRC_ROOT / "session_guard" / "file_changes.py",
}
#: Each folded concept: the names no module defines any more, at any depth, beside the one home that replaced them.
RETIRED = (
    "_writes_files",
    "_in_hooks",
    "_hook_directories",
    "_tracked",
    "_reads_stdin_script",
    "_without_reserved_words",
)
#: Who asks each folded home: every screen that decides the concept goes through it.
ASKERS = {
    "without_reserved_words": {"agents/coordinator_commands.py", "session_guard/shell_segments.py"},
    "part_writes_nothing": {"agents/coordinator_classify.py", "session_guard/shell_changes.py"},
    "is_tracked_file": {"agents/own_files.py", "session_guard/deny_list.py"},
    "kept_in_place": {"agents/coordinator_classify.py", "session_guard/deny_list.py"},
    "substitutions": {"agents/coordinator_commands.py", "session_guard/shell_changes.py"},
    "without_shell_reading_names": {"agent_sandbox/runner.py"},
}


def _sources() -> list[tuple[str, ast.Module]]:
    """Every module of the package, the factory-owned ones included, by its path below ``src/teatree``."""
    return [(path.removeprefix(_PACKAGE), tree) for path, tree in every_src_module() if path.startswith(_PACKAGE)]


def _definers(name: str) -> list[str]:
    return [
        relative
        for relative, tree in _sources()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in tree.body)
    ]


@pytest.mark.parametrize("name", sorted(HOMES))
def test_a_shared_screen_concept_is_defined_in_its_home_only(name: str) -> None:
    assert _definers(name) == [str(HOMES[name].relative_to(SRC_ROOT))]


def test_only_the_walk_and_the_readers_place_a_directory_move() -> None:
    callers = sorted(
        relative
        for relative, tree in _sources()
        if any(isinstance(node, ast.Call) and getattr(node.func, "id", "") == "cd_target" for node in walk_nodes(tree))
    )

    assert callers == ["agents/command_walk.py", "agents/coordinator_classify.py", "agents/coordinator_commands.py"]


@pytest.mark.parametrize("name", sorted(CONSTANTS))
def test_a_shared_screen_list_is_assigned_in_its_home_only(name: str) -> None:
    assigners = [
        relative
        for relative, tree in _sources()
        if any(
            isinstance(node, ast.Assign) and any(getattr(target, "id", "") == name for target in node.targets)
            for node in tree.body
        )
    ]

    assert assigners == [str(CONSTANTS[name].relative_to(SRC_ROOT))]


def test_a_folded_screen_concept_has_no_second_definition_at_any_depth() -> None:
    found = [
        f"{relative}:{node.name}"
        for relative, tree in _sources()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name in RETIRED
    ]

    assert found == []


def test_the_safety_hook_test_is_one_method_built_on_the_git_places_home() -> None:
    definers = [
        relative
        for relative, tree in _sources()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "is_safety_hook"
    ]
    rules = (AGENTS / "coordinator_path_rules.py").read_text(encoding="utf-8")

    assert definers == ["agents/coordinator_path_rules.py"]
    assert "GIT_HOOK_PLACE" in rules


@pytest.mark.parametrize("name", sorted(ASKERS))
def test_every_screen_that_decides_a_folded_concept_asks_its_home(name: str) -> None:
    askers = {
        relative
        for relative, tree in _sources()
        if any(isinstance(node, ast.Call) and getattr(node.func, "id", "") == name for node in walk_nodes(tree))
    }

    assert ASKERS[name] <= askers


def _code_strings(tree: ast.Module) -> list[str]:
    prose = {id(node.value) for node in walk_nodes(tree) if isinstance(node, ast.Expr)}
    return [
        node.value
        for node in walk_nodes(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose
    ]


def test_no_shell_screen_spells_the_hooks_directory_itself() -> None:
    spelled = [
        relative
        for relative, tree in _sources()
        if relative.startswith("session_guard/")
        for value in _code_strings(tree)
        if ".git/hooks" in value
    ]

    assert spelled == []


def test_the_reserved_words_that_only_wrap_are_the_ones_the_wrapper_table_unwraps() -> None:
    assert RESERVED_WORDS & WRAPPERS.keys() == WRAPPING_WORDS
