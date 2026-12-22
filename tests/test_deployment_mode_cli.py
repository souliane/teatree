"""The entrypoint checks deployment mode before the instance starts."""

import subprocess
import sys

import pytest

from teatree.deploy_roles import EX_BAD_CALL, EX_USAGE
from teatree.deployment_mode import MODE_SETTING


@pytest.mark.integration
@pytest.mark.parametrize(
    ("env", "argv", "status", "line"),
    [
        pytest.param({}, ["check"], 0, f"{MODE_SETTING}=company (default)", id="unset"),
        pytest.param({MODE_SETTING: " "}, ["check"], 0, f"{MODE_SETTING}=company (default)", id="blank"),
        pytest.param({MODE_SETTING: " personal "}, ["check"], 0, f"{MODE_SETTING}=personal (set)", id="personal"),
        *(
            pytest.param({MODE_SETTING: mode}, ["check"], EX_USAGE, f"{MODE_SETTING}={mode!r}", id=f"invalid-{mode}")
            for mode in ("personl", "Personal", "company,personal", "0")
        ),
        pytest.param({}, [], EX_BAD_CALL, "usage: python -m teatree.deployment_mode check", id="no-word"),
        pytest.param(
            {}, ["check", "worker"], EX_BAD_CALL, "usage: python -m teatree.deployment_mode check", id="extra"
        ),
    ],
)
def test_the_entrypoint_reports_the_mode_or_refuses_to_start(
    env: dict[str, str], argv: list[str], status: int, line: str
) -> None:
    result = subprocess.run(
        [sys.executable, "-P", "-m", "teatree.deployment_mode", *argv],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == status
    assert line in (result.stdout if status == 0 else result.stderr)
    assert not (result.stderr if status == 0 else result.stdout)
