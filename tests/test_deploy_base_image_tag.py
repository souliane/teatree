"""The base image's tag hashes exactly the files its build reads and its build logic, so it changes when one does."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.deploy_layout import BASE_DOCKERFILE, BASE_TAG_SCRIPT
from tests._ci_workflows import IMAGE_BUILD_SCRIPT, PUBLISH_WORKFLOW, REPO_ROOT, dockerfile_copy_sources

BASH = shutil.which("bash") or "/bin/bash"
INPUTS = re.compile(r"^inputs=\(\n(?P<body>.*?)^\)", re.MULTILINE | re.DOTALL)


def _inputs() -> list[str]:
    declared = INPUTS.search((REPO_ROOT / BASE_TAG_SCRIPT).read_text(encoding="utf-8"))
    assert declared is not None
    return declared["body"].split()


def _tag(root: Path, *args: str) -> str:
    return subprocess.run(
        [BASH, str(root / BASE_TAG_SCRIPT), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    for path in (BASE_TAG_SCRIPT, *_inputs()):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / path, tmp_path / path)
    return tmp_path


def test_the_tag_reads_the_dockerfile_every_file_it_copies_and_the_build_logic() -> None:
    copied = dockerfile_copy_sources(REPO_ROOT, [BASE_DOCKERFILE])
    logic = (BASE_TAG_SCRIPT, IMAGE_BUILD_SCRIPT, str(PUBLISH_WORKFLOW))

    assert sorted(_inputs()) == sorted({BASE_DOCKERFILE, *copied, *logic})


def test_the_same_inputs_give_the_same_tag_wherever_they_sit(copy: Path) -> None:
    assert _tag(copy) == _tag(REPO_ROOT)
    assert re.fullmatch(r"[0-9a-f]{24}", _tag(copy))


@pytest.mark.parametrize("changed", _inputs())
def test_a_change_to_any_input_changes_the_tag(copy: Path, changed: str) -> None:
    before = _tag(copy)
    with (copy / changed).open("a", encoding="utf-8") as handle:
        handle.write("\n")

    assert _tag(copy) != before


def test_a_registry_prefix_gives_the_base_images_full_reference(copy: Path) -> None:
    assert _tag(copy, "registry.example/team") == f"registry.example/team/teatree-base:{_tag(copy)}"
