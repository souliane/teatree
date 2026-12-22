from pathlib import Path

import pytest

from tests import _session_resource_guard

_REPO = Path(__file__).resolve().parents[2]


def test_the_overlay_session_fails_a_test_that_leaves_a_thread_running(request: pytest.FixtureRequest) -> None:
    assert request.config.pluginmanager.get_plugin(_session_resource_guard.PLUGIN_NAME) is _session_resource_guard
    assert "_no_thread_outlives_its_test" in request.fixturenames


def test_the_session_registers_the_guard_through_its_one_helper() -> None:
    conftests = [_REPO / "tests" / "conftest.py"]
    calls = {
        path.parent.name: path.read_text(encoding="utf-8").count("_session_resource_guard.register(config)")
        for path in conftests
    }
    direct = [
        path.parent.name for path in conftests if "register(_session_resource_guard" in path.read_text(encoding="utf-8")
    ]
    assert calls == {"tests": 1}
    assert direct == []
