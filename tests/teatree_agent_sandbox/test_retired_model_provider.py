"""Retired model providers cannot be selected or probed; the retained login/API lanes remain usable."""

import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from teatree.agent_sandbox.placement import RunRequest, RunTerms
from teatree.box_probe.box_probe_rows import Row, State
from teatree.deploy_layout import DEPLOY_DIR
from teatree.smoke.smoke_rubric import WORKED
from teatree.smoke.worker_host_probes import WorkerHostProbes
from tests._ci_workflows import workflow_paths

_ROOT = Path(__file__).resolve().parents[2]
_RETIRED = ("vertex", "claude_vertex")


def test_retired_provider_entrypoints_are_not_published() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    published = project["project"].get("entry-points", {}).get("teatree.harnesses", {})
    assert not set(_RETIRED).intersection(published)


def test_host_model_route_check_uses_configured_lanes_without_a_cloud_model_probe() -> None:
    calls = []

    def retired_request():
        calls.append("unexpected retired model request")
        message = "the host check reached a retired paid model probe"
        raise AssertionError(message)

    with patch.dict(sys.modules, {"teatree.agent_sandbox.vertex_probe": SimpleNamespace(host_row=retired_request)}):
        result = WorkerHostProbes(
            model_route_rows=lambda: [Row("configured lane", State.OK, "a login has room")]
        ).model_routes(None)

    assert calls == []
    assert result.result == WORKED


def test_no_retired_provider_remains_in_python_runtime_or_published_settings() -> None:
    matches = []
    for path in sorted((_ROOT / "src").rglob("*.py")):
        if "migrations" in path.parts:
            continue
        source = path.read_text()
        if path == _ROOT / "src/teatree/agents/claude_cli_spawn.py":
            # Only this exact disabled child-env entry may name the retired SDK redirect.
            source = source.replace('"CLAUDE_CODE_USE_VERTEX": ""', "")
        if "vertex" in str(path.relative_to(_ROOT)).lower() or "vertex" in source.lower():
            matches.append(str(path.relative_to(_ROOT)))
    assert matches == []


def test_slot_run_protocol_carries_no_retired_provider_grant() -> None:
    assert "vertex" not in RunRequest.__annotations__
    assert "vertex" not in RunTerms.__dataclass_fields__
    assert "lease_file" not in RunTerms.__dataclass_fields__


def test_retired_provider_is_absent_from_packaging_manifests_and_frontend_routes() -> None:
    paths = [
        _ROOT / name
        for name in (
            "pyproject.toml",
            "tach.toml",
            "src/teatree/agent_sandbox/t3_routes.toml",
        )
    ]
    paths.extend(
        path
        for path in (_ROOT / DEPLOY_DIR).rglob("*")
        if path.is_file() and path.suffix in {".yaml", ".yml", ".toml", ".json"}
    )
    paths.extend((_ROOT / "src").rglob("*.html"))
    paths.extend(_ROOT / path for path in workflow_paths(_ROOT))
    assert [str(path.relative_to(_ROOT)) for path in paths if "vertex" in path.read_text().lower()] == []
