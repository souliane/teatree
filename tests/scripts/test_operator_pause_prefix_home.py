"""The operator-pause marker has one home: every reader asks ``task_operator_pause.is_operator_paused``."""

from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = _SRC / "core" / "modelkit" / "task_failure_taxonomy.py"
_LITERAL = '"operator_paused: "'


def test_the_pause_prefix_is_spelled_only_in_its_home() -> None:
    spelled = sorted(
        str(path.relative_to(_SRC))
        for path in _SRC.rglob("*.py")
        if "migrations" not in path.parts and path != _HOME and _LITERAL in path.read_text(encoding="utf-8")
    )

    assert spelled == []


def test_the_home_still_spells_it() -> None:
    assert _LITERAL in _HOME.read_text(encoding="utf-8")
