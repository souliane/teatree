"""Every argv that starts a checkout's own install, build, serve or test tooling is refused by one home, or named here.

Counted per module, so a new argv in a module already listed fails as surely as one in a new module.
"""

import ast
from pathlib import Path

import pytest

from teatree.utils.git_containment.checkout_content import QualityTool
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME_NAMES = frozenset({"checkout_content_refusal", "refuse_checkout_content", "project_refusal"})
_PROGRAMS = frozenset(
    {
        "prek",
        "direnv",
        "docker",
        "docker-compose",
        "podman",
        "make",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "uv",
        "pip",
        "pipenv",
        "poetry",
        "bash",
        "sh",
        "/bin/sh",
        "/bin/bash",
        "zsh",
        "node",
        "nx",
        "tox",
        "nox",
    }
)
ROUTED = "calls the refusal home before it starts anything"
_DAEMON = "acts on the container runtime's own objects by name; reads no checkout"
_NAMES_ONLY = "names commands to recognise them; starts nothing"
#: Each module that spells such an argv: how many, and why it is allowed.
_RUNNERS: dict[str, tuple[int, str]] = {
    "teatree/agent_sandbox/push_gates.py": (1, "the image's own gate scripts"),
    "teatree/agent_sandbox/runner.py": (1, "the run pod's own runner: what it starts runs in the run pod"),
    "teatree/agent_sandbox/slot_jobs.py": (2, "prek's pre-push hooks and that step's name: a typed job in a run pod"),
    "teatree/agent_sandbox/slot_tests.py": (1, "a checkout's tests, run in a run slot"),
    "teatree/agents/coordinator_limit_rules.py": (1, _NAMES_ONLY),
    "teatree/cli/doctor/checks_container_env.py": (2, _DAEMON),
    "teatree/cli/doctor/checks_runtime.py": (2, _DAEMON),
    "teatree/cli/eval/docker.py": (3, "builds and runs teatree's own source tree for the eval container"),
    "teatree/cli/reap_orphan_groups.py": (2, _NAMES_ONLY),
    "teatree/cli/recommended_authorizations.py": (1, _NAMES_ONLY),
    "teatree/cli/tools.py": (1, "the installed overlay's own script, not a checkout's"),
    # The cheap gates, the version probe, and the expected two-word version banner.
    "teatree/cli/verify_gates.py": (3, ROUTED),
    "teatree/core/gates/command_runners.py": (1, _NAMES_ONLY),
    "teatree/core/management/commands/_e2e_external.py": (1, ROUTED),
    "teatree/core/management/commands/_e2e_in_tree.py": (1, ROUTED),
    "teatree/core/management/commands/_e2e_runners.py": (5, ROUTED),
    "teatree/core/management/commands/_workspace/cleanup.py": (1, _DAEMON),
    "teatree/core/management/commands/run.py": (1, ROUTED),
    "teatree/core/management/commands/worktree.py": (
        2,
        "lists a compose project's containers by name, and smoke-tests teatree's own CLI from the process directory",
    ),
    "teatree/core/prek_hook.py": (
        2,
        "`prek validate-config` parses the configuration and `prek install` writes the hook shims; "
        "neither runs anything the checkout names",
    ),
    "teatree/core/runners/worktree_provision.py": (1, ROUTED),
    # Stop and down share the same Compose command builder.
    "teatree/core/runners/worktree_start.py": (5, ROUTED),
    "teatree/core/worktree/reconcile.py": (1, _DAEMON),
    "teatree/core/worktree/stack_probe.py": (1, _DAEMON),
    "teatree/eval/eval_sandbox.py": (1, "an eval scenario's command, in the scenario's own scratch world"),
    "teatree/hooks/secret_file_print_detect.py": (3, _NAMES_ONLY),
    "teatree/mutant_table/engine.py": (4, ROUTED),
    "teatree/quality/mutation_run.py": (1, ROUTED),
    "teatree/ticket_database/checkout_pytest.py": (1, "the argv a run pod runs (agent_sandbox.slot_tests)"),
    "teatree/utils/django_db/dslr.py": (1, ROUTED),
    "teatree/utils/django_db/runner.py": (2, ROUTED),
    "teatree/utils/loopback_forward.py": (3, "runs inside a container already started; reads no checkout"),
    "teatree/utils/ports.py": (1, "reads a compose project's published ports by name; reads no checkout"),
}


#: The callers of ``runner_prefix`` that do not refuse themselves, and the proof that covers them instead.
_PREFIX_USERS = {
    "teatree/cli/overlay.py": "runner_prefix refuses a project outside installed_roots (project_refusal)",
    "teatree/utils/django_db/runner.py": "defines runner_prefix, which asks project_refusal first",
}


#: Each quality tool a role hands to a run pod, and the command that must ask the route for that very tool first.
_QUALITY_COMMANDS = {
    QualityTool.VERIFY_GATES: "teatree/cli/verify_gates.py",
    QualityTool.PUSH_GATE: "teatree/cli/push_gate_tools.py",
    QualityTool.REVIEW_EVIDENCE: "teatree/cli/review_evidence_tools.py",
    QualityTool.REVERT_SWEEP: "teatree/cli/revert_sweep_tools.py",
    QualityTool.MUTATION_RUN: "teatree/cli/mutation.py",
    QualityTool.MUTANT_TABLE: "teatree/ops/management/commands/mutant_table.py",
}


def _relative(path: Path) -> str:
    return path.resolve().relative_to(_SRC.resolve()).as_posix()


def _word(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _runner_argvs(tree: ast.Module) -> int:
    """List or tuple literals led by such a program, or handed to a call with one anywhere (behind a wrapper)."""
    handed = {
        id(argument)
        for call in walk_nodes(tree)
        if isinstance(call, ast.Call)
        for argument in [*call.args, *(keyword.value for keyword in call.keywords)]
    }
    return sum(
        1
        for node in walk_nodes(tree)
        if isinstance(node, ast.List | ast.Tuple)
        and node.elts
        and (_word(node.elts[0]) in _PROGRAMS or (id(node) in handed and _PROGRAMS & {_word(e) for e in node.elts}))
    )


def _calls_the_home(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Name) and node.id in _HOME_NAMES for node in walk_nodes(tree))


def _spelled(modules: list[tuple[Path, ast.Module]]) -> dict[str, int]:
    return {_relative(path): count for path, tree in modules if (count := _runner_argvs(tree))}


def _modules() -> list[tuple[Path, ast.Module]]:
    return list(iter_all_parsed_modules(_SRC))


def test_every_checkout_tooling_argv_is_in_a_module_named_here_with_its_count() -> None:
    assert _spelled(_modules()) == {name: count for name, (count, _reason) in _RUNNERS.items()}


def test_every_module_said_to_be_routed_calls_the_refusal_home() -> None:
    trees = {_relative(path): tree for path, tree in _modules()}

    assert [
        name for name, (_count, reason) in _RUNNERS.items() if reason == ROUTED and not _calls_the_home(trees[name])
    ] == []


def test_every_caller_of_the_project_runner_refuses_or_is_covered_by_its_proof() -> None:
    unrouted = [
        _relative(path)
        for path, tree in _modules()
        if _relative(path) not in _PREFIX_USERS
        and any(isinstance(node, ast.Name) and node.id == "runner_prefix" for node in walk_nodes(tree))
        and not _calls_the_home(tree)
    ]

    assert unrouted == []


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ('run_checked(["npm", "ci"])\n', 1),
        ('cmd = ["npm", "ci"] if lock else ["npm", "install"]\n', 2),
        ('run_streamed(["timeout", "60s", "prek", "run"])\n', 1),
        ('RUNNER = ("uv", "run", "--group", "mutation")\n', 1),
        ('return ["git", "status"]\n', 0),
        ('LABELS = ["docs", "make"]\n', 0),
    ],
    ids=["call", "conditional", "behind-a-wrapper", "constant", "other-program", "a-word-not-leading"],
)
def test_the_walk_counts_a_new_checkout_tooling_argv(source: str, count: int) -> None:
    assert _runner_argvs(ast.parse(source)) == count


def _asks_the_route_for(tree: ast.Module, tool: QualityTool) -> bool:
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "run"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "QualityJobRoute"
        and call.args
        and isinstance(named := call.args[0], ast.Attribute)
        and isinstance(named.value, ast.Name)
        and (named.value.id, named.attr) == ("QualityTool", tool.name)
        for call in walk_nodes(tree)
    )


def test_every_quality_tool_has_a_command_that_asks_the_run_pod_route_for_it() -> None:
    trees = {_relative(path): tree for path, tree in _modules()}

    assert set(_QUALITY_COMMANDS) == set(QualityTool)
    assert [tool for tool, name in _QUALITY_COMMANDS.items() if not _asks_the_route_for(trees[name], tool)] == []
