"""Every path a lane-b tool opens goes through the root that holds it; only a registered skill file opens otherwise."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.lane_b import filesystem
from teatree.agents.lane_b.confined_files import ConfinedRoots, LinkInPathError, OutsideEveryRootError
from teatree.agents.lane_b.filesystem import build_filesystem_toolset
from teatree.agents.skill_files import NO_SKILL_FILES, SkillFileIndex

LANE_B = Path(filesystem.__file__).parent
WORKER_TEXT = "text only the worker holds"


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    checkout, read_root, skills = tmp_path / "checkout", tmp_path / "read-root", tmp_path / "skills"
    (skills / "demo" / "references").mkdir(parents=True)
    (skills / "demo" / "SKILL.md").write_text("a registered skill file", encoding="utf-8")
    checkout.mkdir()
    read_root.mkdir()
    (read_root / "doc.txt").write_text("a line of the read root", encoding="utf-8")
    worker = tmp_path / "worker.txt"
    worker.write_text(WORKER_TEXT, encoding="utf-8")
    return {"checkout": checkout, "read_root": read_root, "skills": skills, "worker": worker, "tmp": tmp_path}


def _read(toolset: object, path: str) -> str:
    return toolset.tools["Read"].function(path)


def test_a_target_under_a_read_root_that_became_a_link_to_a_file_outside_is_refused(layout: dict[str, Path]) -> None:
    real = filesystem.resolve_readable

    def linked_after_the_check(*args: object) -> Path:
        target = real(*args)
        target.unlink()
        target.symlink_to(layout["worker"])
        return target

    tools = build_filesystem_toolset(layout["checkout"], read_roots=(layout["read_root"],))
    with (
        patch.object(filesystem, "resolve_readable", linked_after_the_check),
        pytest.raises(LinkInPathError, match="link"),
    ):
        _read(tools, str(layout["read_root"] / "doc.txt"))


def test_a_file_under_a_read_root_is_read_through_the_read_roots_own_opener(layout: dict[str, Path]) -> None:
    tools = build_filesystem_toolset(layout["checkout"], read_roots=(layout["read_root"],))

    assert _read(tools, str(layout["read_root"] / "doc.txt")) == "a line of the read root"


def test_a_registered_skill_file_still_opens(layout: dict[str, Path]) -> None:
    index = SkillFileIndex.build([layout["skills"]])
    tools = build_filesystem_toolset(layout["checkout"], skill_files=index)

    assert _read(tools, "skills/demo/SKILL.md") == "a registered skill file"


def test_a_path_the_index_does_not_register_never_takes_the_plain_route(layout: dict[str, Path]) -> None:
    index = SkillFileIndex.build([layout["skills"]])
    confined = ConfinedRoots(layout["checkout"], (), index)

    with (
        patch.object(Path, "open", side_effect=AssertionError("a plain open was taken")),
        pytest.raises(OutsideEveryRootError, match="under no root"),
    ):
        confined.reader(layout["worker"])


def test_a_target_under_no_root_is_refused_by_name_and_the_skill_only_toolset_agrees(layout: dict[str, Path]) -> None:
    for confined in (ConfinedRoots(layout["checkout"]), ConfinedRoots(None, (), NO_SKILL_FILES)):
        with pytest.raises(OutsideEveryRootError, match="under no root"):
            confined.reader(layout["worker"])

    with pytest.raises(OutsideEveryRootError, match="under no root"):
        ConfinedRoots(layout["checkout"], (layout["read_root"],)).write_text(layout["read_root"] / "doc.txt", "x")


_PLAIN_FILE_CALLS = {"open", "read_text", "write_text", "read_bytes", "write_bytes", "mkstemp", "fdopen"}


def _plain_file_calls(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        receiver = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else ""
        if name in _PLAIN_FILE_CALLS and receiver != "confined":
            found.append(f"{path.name}:{node.lineno} {name}")
    return found


def test_no_lane_b_module_opens_a_path_but_the_one_opener() -> None:
    outside_the_opener = [
        call
        for path in sorted(LANE_B.glob("*.py"))
        if path.name != "confined_files.py"
        for call in _plain_file_calls(path)
    ]

    assert outside_the_opener == []


def test_the_plain_open_sits_in_the_one_choice_of_opener() -> None:
    tree = ast.parse((LANE_B / "confined_files.py").read_text(encoding="utf-8"))
    chooser = next(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == "ConfinedRoots")
    plain = [
        node
        for node in ast.walk(chooser)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "open"
    ]

    assert len(plain) == 1
