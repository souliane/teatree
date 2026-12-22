import ast

from tests.conformance._src_tree import SRC_DIR, every_src_module, parsed_file

_RUN_COMMAND_HOME = "teatree/core/overlays/runtime.py"


def _calls_in(path: str) -> set[str]:
    return {
        ast.unparse(node.func).rsplit(".", 1)[-1]
        for node in ast.walk(parsed_file(SRC_DIR / path))
        if isinstance(node, ast.Call)
    }


def _branches_on_run_command(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "isinstance"
        and len(node.args) == 2
        and "RunCommand" in ast.unparse(node.args[1])
        for node in ast.walk(tree)
    )


def test_run_and_service_launch_share_the_command_normalizer() -> None:
    for path in ("core/management/commands/run.py", "core/runners/service_launch.py"):
        assert {"command_argv", "command_cwd", "command_env"} <= _calls_in(path), path


def test_only_the_runtime_hooks_read_a_list_or_run_command() -> None:
    readers = [path for path, tree in every_src_module() if _branches_on_run_command(tree)]

    assert readers == [_RUN_COMMAND_HOME]


def test_review_delta_reads_changed_paths_through_the_branch_reader() -> None:
    path = "core/review/review_delta.py"
    assert "changed_files" in _calls_in(path)
    assert "--name-only" not in (SRC_DIR / path).read_text(encoding="utf-8")
