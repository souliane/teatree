# test-path: cross-cutting
"""A GitLab delivery is turned into an ``IngestionRecord`` in one place, whichever way it arrived."""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = "core/views/_gitlab_record.py"
_ALLOWED = {(_HOME, "gitlab_ingestion_record"), ("loop/scanners/gitlab_events.py", "_dead_letter")}


def _is_gitlab_source(call: ast.Call) -> bool:
    return any(keyword.arg == "source" and "gitlab" in ast.unparse(keyword.value).lower() for keyword in call.keywords)


def _gitlab_record_builders(tree: ast.AST) -> list[str]:
    builders: list[str] = []
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            builders.extend(
                function.name
                for call in ast.walk(function)
                if isinstance(call, ast.Call)
                and ast.unparse(call.func).endswith("IngestionRecord")
                and _is_gitlab_source(call)
            )
    return builders


def _builders_by_module() -> set[tuple[str, str]]:
    return {
        (str(path.relative_to(_SRC)), name)
        for path in _SRC.rglob("*.py")
        for name in _gitlab_record_builders(ast.parse(path.read_text(encoding="utf-8")))
    }


def test_only_the_normalizer_and_the_relay_dead_letter_build_a_gitlab_record() -> None:
    assert _builders_by_module() == _ALLOWED


def test_the_pin_sees_a_builder_it_would_refuse() -> None:
    tree = ast.parse(
        "def sneaky():\n    return IngestionRecord(source=IncomingEvent.Source.GITLAB, idempotency_key='k')\n"
    )

    assert _gitlab_record_builders(tree) == ["sneaky"]
