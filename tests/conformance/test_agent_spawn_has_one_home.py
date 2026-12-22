"""An agent starts only through a spawn the sandbox rewrites, so a second way to run one cannot come back.

An agent run is a model driven with tools, a shell or file access. Every ``claude`` child goes through the run-pod
launcher, one-shots included. A model call this process makes itself with none of the three (the judge's API call, a
compaction summary, a stub-tool eval) is not an agent run, which is why its constructor may appear in the lists below.
"""

import ast

import pytest

from tests.conformance._src_tree import calling_sites, calls, every_src_module, walk_nodes

SDK, CHILDREN = "claude_agent_sdk", frozenset({"ClaudeSDKClient", "query"})
PYDANTIC, MODELS = "pydantic_ai", frozenset({"Agent"})
#: Every module that starts a ``claude`` child, with the call that hands its options to the sandbox.
SANDBOXED_CHILDREN = {
    "teatree/agents/harness.py": "prepared_spawn",
    "teatree/eval/api_runner.py": "build_sdk_options",
    "teatree/eval/judge.py": "build_sdk_options",
}
#: The harness (its factory refuses a run in the cluster), the judge (no tools) and the eval runner (stub tools).
IN_PROCESS_MODELS = frozenset(
    {"teatree/agents/harness.py", "teatree/eval/judge.py", "teatree/eval/pydantic_ai_runner.py"}
)
#: ``t3 agent`` (refused in the cluster), the two ways the factory starts a git, and ``t3`` handing a container
#: exec's launch to its own command.
PROCESS_REPLACEMENTS = frozenset(
    {
        "teatree/cli/agent.py",
        "teatree/agent_sandbox/git_guard.py",
        "teatree/utils/git_containment/process.py",
        "teatree/cli/outside_launch.py",
    }
)


def constructs(tree: ast.Module, module: str, names: frozenset[str]) -> bool:
    """Whether *tree* calls one of *names* of *module*, however the import binds it."""
    bound = {
        alias.asname or alias.name
        for node in walk_nodes(tree)
        if isinstance(node, ast.ImportFrom) and node.module == module
        for alias in node.names
        if alias.name in names
    }
    return any(
        (isinstance(node.func, ast.Name) and node.func.id in bound)
        or (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in names
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == module
        )
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
    )


def _tree_of(wanted: str) -> ast.Module:
    return next(tree for path, tree in every_src_module() if path == wanted)


def test_every_claude_child_is_started_by_a_known_module_that_applies_the_sandbox() -> None:
    starting = {path for path, tree in every_src_module() if constructs(tree, SDK, CHILDREN)}

    assert starting == set(SANDBOXED_CHILDREN)
    assert [path for path, prepare in SANDBOXED_CHILDREN.items() if not calls(_tree_of(path), prepare)] == []
    assert calls(_tree_of("teatree/agents/claude_cli_spawn.py"), "sandboxed_options")
    assert calls(_tree_of("teatree/eval/api_runner.py"), "agent_sandbox_options")


def test_a_model_is_driven_in_this_process_only_where_it_runs_no_agent() -> None:
    assert {path for path, tree in every_src_module() if constructs(tree, PYDANTIC, MODELS)} == IN_PROCESS_MODELS
    assert calling_sites("PydanticAiHarness") == ["teatree/agents/harness.py"]
    assert calls(_tree_of("teatree/agents/harness.py"), "pydantic_ai_run_refusal")
    assert calls(_tree_of("teatree/agents/pydantic_ai_isolation.py"), "in_process_agent_refusal")


def test_a_process_is_replaced_by_an_agent_only_behind_the_cluster_refusal() -> None:
    names = ("execv", "execve", "execvp", "execvpe", "execl", "execlp", "posix_spawn")

    assert {path for name in names for path in calling_sites(name)} == PROCESS_REPLACEMENTS
    assert calls(_tree_of("teatree/cli/agent.py"), "in_process_agent_refusal")


@pytest.mark.parametrize(
    "planted",
    [
        'from claude_agent_sdk import query as ask\nask(prompt="x")\n',
        "from claude_agent_sdk import ClaudeSDKClient\nClaudeSDKClient()\n",
        "import claude_agent_sdk\nclaude_agent_sdk.query(prompt='x')\n",
    ],
    ids=["aliased", "imported-name", "module-attribute"],
)
def test_a_planted_second_spawn_is_found(planted: str) -> None:
    assert constructs(ast.parse(planted), SDK, CHILDREN)


def test_a_method_that_only_shares_the_name_is_not_a_spawn() -> None:
    assert not constructs(ast.parse("def run(session):\n    session.query('x')\n"), SDK, CHILDREN)
