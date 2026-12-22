from pathlib import Path

import pytest

from teatree.skill_support import index as skill_index
from tests._pydantic_mcp_stub import a_pydantic_run_serves_no_in_process_mcp

__all__ = ["a_pydantic_run_serves_no_in_process_mcp"]


@pytest.fixture(autouse=True)
def installed_agent_test_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real fixture bodies satisfy strict preflight without the developer's installed stack skills; registered as an
    # install root because a folder no installer manages may not satisfy a declared apm pin.
    fixture_skills = Path(__file__).parents[1] / "fixtures" / "agent_skills"
    original_roots = skill_index.install_roots
    monkeypatch.setattr(skill_index, "install_roots", lambda: [fixture_skills, *original_roots()])
