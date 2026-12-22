import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_PRE_COMMIT = _REPO_ROOT / ".pre-commit-config.yaml"

_RUFF_HOOK_REPO = "repo: https://github.com/astral-sh/ruff-pre-commit"
#: ``yaml.safe_load`` drops comments, and the release tag lives only in the ``# vX`` one.
_RUFF_HOOK_TAG = re.compile(re.escape(_RUFF_HOOK_REPO) + r"\s*\n\s*rev: \S+\s+# v(\S+)")


def _declared_ruff_requirements() -> list[Requirement]:
    data = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    project = data["project"]
    specs: list[str] = list(project.get("dependencies", []))
    for group in (*project.get("optional-dependencies", {}).values(), *data.get("dependency-groups", {}).values()):
        specs.extend(item for item in group if isinstance(item, str))
    return [requirement for requirement in map(Requirement, specs) if canonicalize_name(requirement.name) == "ruff"]


def test_the_ruff_pin_moves_in_lockstep_with_the_pre_commit_hook() -> None:
    config = _PRE_COMMIT.read_text(encoding="utf-8")
    hook_tags = _RUFF_HOOK_TAG.findall(config)
    assert hook_tags, f"no `{_RUFF_HOOK_REPO}` entry with a `# vX` rev tag in {_PRE_COMMIT.name}"
    assert len(hook_tags) == config.count(_RUFF_HOOK_REPO), "a ruff-pre-commit rev lost its `# vX` tag"
    (ruff,) = _declared_ruff_requirements()
    pinned = {spec.version for spec in ruff.specifier if spec.operator == "=="}
    assert set(hook_tags) == pinned, (
        f"pyproject pins ruff {pinned} but the CI-gating hook runs {set(hook_tags)}: local lint "
        "measures a different rule set than the gate enforces"
    )
