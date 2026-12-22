from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]


def test_shared_skills_name_the_running_overlay_in_commands() -> None:
    fixed_commands = [
        path.relative_to(_REPO).as_posix()
        for path in (_REPO / "skills").rglob("*.md")
        if "t3 teatree" in path.read_text(encoding="utf-8")
    ]
    assert fixed_commands == []


def test_merge_and_provisioning_hints_do_not_require_the_bundled_overlay() -> None:
    fixed_commands = [
        path
        for path in (
            "src/teatree/core/gates/schema_guard.py",
            "src/teatree/cli/doctor/checks_bootstrap.py",
        )
        if "t3 teatree" in (_REPO / path).read_text(encoding="utf-8")
    ]
    assert fixed_commands == []
