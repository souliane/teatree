"""The standalone replay and the all-lanes command share one transcript reader."""

import ast
from pathlib import Path


def test_the_eval_commands_have_one_replay_reader() -> None:
    cli = Path(__file__).resolve().parents[2] / "src/teatree/cli/eval"
    readers = []
    for path in cli.glob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef):
                functions = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
                if {"parse_session_jsonl", "replay"} <= functions:
                    readers.append(path.name)
    assert readers == ["transcript_replay.py"]
