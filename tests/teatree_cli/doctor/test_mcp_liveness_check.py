"""``_check_teatree_mcp_liveness`` — the EXERCISING, hard-FAIL MCP gate.

The pre-existing registration check is a WARN by design, and a WARN is what let a
dead MCP server survive a whole session: one advisory line among ~twenty, most of the
others benign host/container artifacts. These pin the two properties that make this
check different — it FAILS (returns ``False``, so it gates ``t3 doctor check``'s exit
code) and it EXERCISES (a registration that exists proves nothing; that night the
server was registered and dead).
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.cli.doctor.checks_mcp import _check_teatree_mcp_liveness, _resolve_registered_mcp_command
from teatree.generation import IMAGE_ENV_REMEDY
from teatree.mcp.liveness import McpExerciseOutcome, McpFailureCause
from teatree.utils.dep_skew import VersionSkew

_LIVENESS = "teatree.cli.doctor.checks_mcp"
_SKEW = [VersionSkew(name="mcp", declared=">=2,<3", installed="1.28.1")]


def test_doctor_exercises_the_stdio_command_a_dispatch_launches() -> None:
    with patch(f"{_LIVENESS}.shutil.which", return_value="/usr/bin/t3"):
        assert _resolve_registered_mcp_command() == ["/usr/bin/t3", "mcp", "serve"]


@pytest.fixture
def no_skew(tmp_path: Path):
    """A resolvable, current source tree — so the exercise verdict is what is under test."""
    (tmp_path / "pyproject.toml").write_text("[project]\ndependencies = []\n", encoding="utf-8")
    with (
        patch("teatree.utils.dep_drift.editable_source_path", return_value=tmp_path),
        patch("teatree.utils.dep_skew.find_version_skew", return_value=[]),
        patch(f"{_LIVENESS}.shutil.which", return_value="/usr/bin/t3"),
    ):
        yield tmp_path


def _exercise(outcome: McpExerciseOutcome):
    return patch("teatree.mcp.liveness.exercise_mcp_server", return_value=outcome)


class TestADeadServerIsAHardFail:
    @pytest.mark.parametrize(
        ("cause", "expected_remedy_fragment"),
        [
            (McpFailureCause.STALE_TOOL_ENV, IMAGE_ENV_REMEDY),
            (McpFailureCause.UNREACHABLE_CONTROL_DB, "cannot open the control DB"),
            (McpFailureCause.SLOW_STARTUP, "AppConfig.ready()"),
        ],
    )
    def test_each_cause_fails_and_names_its_remedy(
        self, no_skew: Path, capsys, cause: McpFailureCause, expected_remedy_fragment: str
    ) -> None:
        outcome = McpExerciseOutcome(ok=False, elapsed=3.0, cause=cause, stderr_excerpt="the real trace")
        with _exercise(outcome):
            result = _check_teatree_mcp_liveness()

        out = capsys.readouterr().out
        assert result is False, "an unusable MCP server must gate the doctor exit code"
        assert "FAIL" in out
        assert "WARN" not in out, "this finding must not be scrollable-past advice"
        assert expected_remedy_fragment in out

    def test_the_captured_stderr_is_printed(self, no_skew: Path, capsys) -> None:
        """`claude mcp list` only ever says `Connection closed` — the trace is the deliverable."""
        outcome = McpExerciseOutcome(
            ok=False,
            elapsed=2.0,
            cause=McpFailureCause.UNREACHABLE_CONTROL_DB,
            stderr_excerpt="OperationalError: unable to open database file",
        )
        with _exercise(outcome):
            _check_teatree_mcp_liveness()

        assert "unable to open database file" in capsys.readouterr().out

    def test_a_usable_server_passes(self, no_skew: Path, capsys) -> None:
        with _exercise(McpExerciseOutcome(ok=True, elapsed=1.2)):
            assert _check_teatree_mcp_liveness() is True

        assert "FAIL" not in capsys.readouterr().out


class TestVersionSkewIsFailedAndRepaired:
    def test_skew_fails_and_names_the_side_it_found(self, no_skew: Path, capsys) -> None:
        with (
            patch("teatree.utils.dep_skew.find_version_skew", return_value=_SKEW),
            _exercise(McpExerciseOutcome(ok=True, elapsed=1.0)),
        ):
            result = _check_teatree_mcp_liveness()

        out = capsys.readouterr().out
        assert result is False, "an env drifted from pyproject.toml must gate the exit code"
        assert "FAIL" in out
        assert "mcp declares '>=2,<3' but 1.28.1 is installed" in out
        assert "HOST tool env" in out or "CONTAINER env" in out, "the operator must know which side is stale"


class TestASkewNamesTheImageAsTheFix:
    def test_a_skewed_env_is_reported_with_the_image_remedy(self, no_skew: Path, capsys) -> None:
        with (
            patch("teatree.utils.dep_skew.find_version_skew", return_value=_SKEW),
            _exercise(McpExerciseOutcome(ok=True, elapsed=1.0)),
        ):
            assert _check_teatree_mcp_liveness() is False

        assert IMAGE_ENV_REMEDY in capsys.readouterr().out


class TestASlowServerWarnsInsteadOfFailing:
    def test_an_over_budget_but_answering_server_does_not_gate_the_exit_code(self, no_skew: Path, capsys) -> None:
        """A container-restart window produced an 11.6s handshake from a healthy server."""
        outcome = McpExerciseOutcome(ok=True, elapsed=11.6, cause=McpFailureCause.SLOW_STARTUP, slow=True)
        with _exercise(outcome):
            assert _check_teatree_mcp_liveness() is True

        out = capsys.readouterr().out
        assert "WARN" in out
        assert "FAIL" not in out, "a transient must not lock the factory out of its own MCP server"
        assert "11.6s" in out


class TestOnlyAnUnrunnableCheckDegrades:
    def test_no_t3_on_path_warns_rather_than_failing(self, tmp_path: Path, capsys) -> None:
        with (
            patch("teatree.utils.dep_drift.editable_source_path", return_value=None),
            patch(f"{_LIVENESS}.shutil.which", return_value=None),
        ):
            assert _check_teatree_mcp_liveness() is True

        assert "WARN" in capsys.readouterr().out

    def test_an_unspawnable_server_warns_rather_than_failing(self, no_skew: Path, capsys) -> None:
        with patch("teatree.mcp.liveness.exercise_mcp_server", side_effect=OSError("no fork")):
            assert _check_teatree_mcp_liveness() is True

        assert "WARN" in capsys.readouterr().out
