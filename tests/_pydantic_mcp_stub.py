"""The one stub that gives a Pydantic run no teatree MCP toolset, registered by the directories that need it."""

import pytest


@pytest.fixture(autouse=True)
def a_pydantic_run_serves_no_in_process_mcp(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The toolset reads its caller on another thread, where a test's open transaction leaves the table locked."""
    if request.node.get_closest_marker("serves_in_process_mcp") is None:
        monkeypatch.setattr("teatree.agents.lane_b.toolsets.build_mcp_toolsets", lambda **_kwargs: [])
