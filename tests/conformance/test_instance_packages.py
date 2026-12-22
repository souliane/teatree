"""Every instance package is a package of ``teatree``, and the lint hook judges all of the source."""

from pathlib import Path

import yaml

from teatree.instance_packages import INSTANCE_DIRS

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_every_instance_package_is_a_package() -> None:
    assert [directory for directory in INSTANCE_DIRS if not (REPO_ROOT / directory / "__init__.py").is_file()] == []


def test_the_lint_hook_judges_everything_but_the_tests_whose_names_and_imports_a_second_one_judges() -> None:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    ruff = [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "ruff-check"]

    assert [(hook.get("files"), hook.get("exclude")) for hook in ruff] == [(None, "^tests/"), ("^tests/", None)]
    assert "--select" not in ruff[0]["args"]
    assert ruff[1]["args"][:2] == ["--select", "F,I,E9"]
