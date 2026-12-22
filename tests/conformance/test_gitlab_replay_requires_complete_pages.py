"""Every GitLab replay list goes through the transport's complete-page check."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_replay_lists_cannot_accept_a_partial_result() -> None:
    for module in ("loop/scanners/gitlab_replay.py", "backends/gitlab/replay_pipelines.py"):
        tree = parsed_file(REPO_ROOT / "src/teatree" / module)
        for call in ast.walk(tree):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "get_json_paginated"
            ):
                assert any(
                    kw.arg == "require_list" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in call.keywords
                ), (module, call.lineno)
