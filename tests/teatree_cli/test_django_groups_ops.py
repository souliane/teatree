"""Every instance command is reachable from exactly one ``t3 teatree`` group, and each group lists its real verbs."""

import ast
from pathlib import Path

from teatree.cli.django_groups import DJANGO_GROUPS
from teatree.cli.django_groups_ops import OPS_GROUPS

COMMANDS_DIR = Path(__file__).resolve().parents[2] / "src" / "teatree" / "ops" / "management" / "commands"


def _command_names() -> set[str]:
    return {path.stem for path in COMMANDS_DIR.glob("*.py") if not path.name.startswith("_")}


def _verbs(class_node: ast.ClassDef) -> set[str]:
    verbs = set()
    for method in class_node.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for decorator in method.decorator_list:
            call = decorator if isinstance(decorator, ast.Call) else None
            target = call.func if call else decorator
            if not (isinstance(target, ast.Name) and target.id == "command"):
                continue
            named = [kw.value.value for kw in (call.keywords if call else []) if kw.arg == "name"]
            verbs.add(named[0] if named else method.name.replace("_", "-"))
    return verbs


def _declared_verbs(command: str) -> set[str]:
    classes = {}
    for path in COMMANDS_DIR.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef):
                classes[path.stem, node.name] = node
    command_class = classes[command, "Command"]
    verbs = _verbs(command_class)
    for base in command_class.bases:
        verbs |= next(
            (_verbs(node) for (_, name), node in classes.items() if isinstance(base, ast.Name) and name == base.id),
            set(),
        )
    return verbs


def test_every_instance_command_is_the_command_of_exactly_one_group() -> None:
    reached = [group.command_name or name for name, group in DJANGO_GROUPS.items()]

    assert sorted(command for command in reached if command in _command_names()) == sorted(_command_names())


def test_each_instance_group_is_named_after_its_command() -> None:
    assert set(OPS_GROUPS) == _command_names()
    assert all(not group.command_name for group in OPS_GROUPS.values())


def test_every_instance_group_runs_in_the_core_runtime() -> None:
    assert all(group.core_dispatch for group in OPS_GROUPS.values())


def test_each_group_lists_the_verbs_its_command_declares() -> None:
    differing = {
        name: (sorted(sub for sub, _ in group.subcommands), sorted(_declared_verbs(name)))
        for name, group in OPS_GROUPS.items()
        if group.subcommands and {sub for sub, _ in group.subcommands} != _declared_verbs(name)
    }

    assert differing == {}


def test_a_group_without_verbs_names_a_command_with_at_most_its_default_verb() -> None:
    assert all(_declared_verbs(name) <= {"handle"} for name, group in OPS_GROUPS.items() if not group.subcommands)
