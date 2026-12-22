"""Forge and Slack API endpoints and the Slack bearer header are spelled once, in their home module."""

import ast
from collections.abc import Callable
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
SLACK_HOME = "teatree/backends/slack/endpoint.py"
FORGE_HOME = "teatree/utils/forge.py"
FORGE_HOST_HOME = "teatree/forge_identity/forge_auth.py"
SLACK_MODULES = (
    "teatree/backends/slack/",
    "teatree/cli/slack/",
    "teatree/slack_bot/slack_client.py",
    "teatree/forge_writer/slack_log.py",
)


def _is_slack_api(value: object) -> bool:
    return isinstance(value, str) and value.startswith("https://slack.com/api")


def _is_forge_api(value: object) -> bool:
    return value in {"https://gitlab.com/api/v4", "https://api.github.com"}


def _is_forge_host_url(value: object) -> bool:
    return isinstance(value, str) and "://gitlab.com" in value


def _is_authorization_key(value: object) -> bool:
    return value == "Authorization"


def _constants_outside(
    root: Path, wanted: Callable[[object], bool], *, home: str, only: tuple[str, ...] = ()
) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == home or (only and not relative.startswith(only)):
            continue
        tree = parsed_file(path)
        docstrings = {
            id(node.body[0].value)
            for node in walk_nodes(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        found.extend(
            f"{relative}:{node.lineno}"
            for node in walk_nodes(tree)
            if isinstance(node, ast.Constant) and id(node) not in docstrings and wanted(node.value)
        )
    return found


def test_the_slack_api_url_is_spelled_by_its_home_alone() -> None:
    assert _constants_outside(SRC, _is_slack_api, home=SLACK_HOME) == []


def test_the_forge_api_urls_are_spelled_by_their_home_alone() -> None:
    assert _constants_outside(SRC, _is_forge_api, home=FORGE_HOME) == []


def test_the_agent_sandbox_builds_forge_urls_from_the_forge_host() -> None:
    found = _constants_outside(SRC, _is_forge_host_url, home=FORGE_HOST_HOME, only=("teatree/agent_sandbox/",))

    assert found == []


def test_no_slack_module_builds_its_own_authorization_header() -> None:
    assert _constants_outside(SRC, _is_authorization_key, home=SLACK_HOME, only=SLACK_MODULES) == []


def test_the_scan_sees_a_second_spelling_and_skips_a_docstring(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        '"""POSTs to https://slack.com/api/x."""\n\nURL = "https://slack.com/api/auth.test"\n', encoding="utf-8"
    )

    assert _constants_outside(tmp_path, _is_slack_api, home="elsewhere.py") == ["planted.py:3"]


def test_the_scan_honours_the_only_filter(tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text('HEADERS = {"Authorization": "x"}\n', encoding="utf-8")
    (tmp_path / "slack_client.py").write_text('HEADERS = {"Authorization": "x"}\n', encoding="utf-8")

    found = _constants_outside(tmp_path, _is_authorization_key, home="elsewhere.py", only=("slack_client.py",))

    assert found == ["slack_client.py:1"]
