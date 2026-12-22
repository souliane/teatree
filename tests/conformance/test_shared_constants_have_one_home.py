"""A value several packages read is one named constant in the module that owns the behaviour."""

import ast
import functools
from pathlib import Path

import pytest

from tests.conformance._src_tree import python_files

_REPO = Path(__file__).resolve().parents[2]
SOURCE_ROOTS = (_REPO / "src", _REPO / "hooks")

HOMES = {
    "ADMISSION_PRESSURE_SHED_AT": "src/teatree/core/admission_pressure.py",
    "AGENT_MAX_TURNS": "src/teatree/agents/_runner_options.py",
    "ARTIFACT_IDLE_DAYS": "src/teatree/core/cleanup/reclaim_pressure.py",
    "DISK_CACHE_ALLOWLIST": "src/teatree/loop/mechanical_resources.py",
    "DISK_CRIT_FREE_GB": "src/teatree/core/cleanup/reclaim_pressure.py",
    "DISK_FREE_TARGET_GB": "src/teatree/core/cleanup/reclaim_pressure.py",
    "DISK_INODE_CRIT_FREE_PERCENT": "src/teatree/core/cleanup/reclaim_pressure.py",
    "DISK_WARN_FREE_GB": "src/teatree/core/cleanup/reclaim_pressure.py",
    "FORGE_POOL_MAX_CONNECTIONS": "src/teatree/backends/forge_pool.py",
    "KUBERNETES_HOST_VARIABLE": "src/teatree/deploy_roles.py",
    "LOOP_CADENCE_SECONDS": "src/teatree/config/resolution.py",
    "PYDANTIC_AI_MAX_TOKENS": "src/teatree/agents/pydantic_ai_config.py",
    "PYDANTIC_AI_REQUEST_LIMIT": "src/teatree/agents/pydantic_ai_config.py",
    "PRIVACY_FINDINGS_EXIT_CODE": "src/teatree/hooks/pushed_text.py",
    "PRIVACY_MARKER": "src/teatree/hooks/privacy_generic_detectors.py",
    "RAM_CRIT_AVAIL_GB": "src/teatree/loop/scanners/resource_pressure.py",
    "RAM_WARN_AVAIL_GB": "src/teatree/loop/scanners/resource_pressure.py",
    "SCRATCH_RETENTION_DAYS": "src/teatree/core/retention/scratch.py",
    "SECRET_SCAN_MARKER": "src/teatree/hooks/pushed_text.py",
    "SUBAGENT_SPAWN_CEILING": "src/teatree/agents/subagent_ceiling.py",
    "TRANSCRIPT_RETENTION_DAYS": "src/teatree/loops/dream/transcript_retention.py",
    "WATCHDOG_MAX_RUNTIME_SECONDS": "src/teatree/agents/runner_watchdog.py",
    "WORK_CEILING_SECONDS": "src/teatree/agents/round_ceiling.py",
}


def assignment_homes(roots: tuple[Path, ...]) -> dict[str, list[Path]]:
    homes: dict[str, list[Path]] = {}
    for root in roots:
        for path in python_files(root):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                    if isinstance(node, ast.AnnAssign)
                    else []
                )
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in HOMES:
                        homes.setdefault(target.id, []).append(path)
    return homes


@functools.cache
def tree_homes() -> dict[str, list[Path]]:
    return assignment_homes(SOURCE_ROOTS)


@pytest.mark.parametrize(("name", "home"), sorted(HOMES.items()))
def test_a_shared_constant_is_assigned_once_in_its_owning_module(name: str, home: str) -> None:
    assert tree_homes().get(name) == [_REPO / home]


def test_a_second_definition_in_another_module_is_found(tmp_path: Path) -> None:
    (tmp_path / "owner.py").write_text("DISK_CRIT_FREE_GB = 10.0\n", encoding="utf-8")
    (tmp_path / "copy.py").write_text("DISK_CRIT_FREE_GB: float = 10.0\n", encoding="utf-8")

    assert assignment_homes((tmp_path,)) == {"DISK_CRIT_FREE_GB": [tmp_path / "copy.py", tmp_path / "owner.py"]}


def test_an_import_of_the_constant_is_not_a_definition(tmp_path: Path) -> None:
    (tmp_path / "owner.py").write_text("DISK_CRIT_FREE_GB = 10.0\n", encoding="utf-8")
    (tmp_path / "reader.py").write_text(
        "from owner import DISK_CRIT_FREE_GB\nlimit = DISK_CRIT_FREE_GB\n", encoding="utf-8"
    )

    assert assignment_homes((tmp_path,)) == {"DISK_CRIT_FREE_GB": [tmp_path / "owner.py"]}
