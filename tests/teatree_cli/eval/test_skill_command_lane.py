"""Tier-1 lane: ``t3 eval skill-command-validity`` over the live registry.

The lane builds the live CLI registry from the typer app (``command_paths`` /
``command_groups``) and validates every backticked ``t3 …`` in the shipped repo
docs against it — the skills tree, ``agents/*.md``, ``BLUEPRINT.md`` and
``docs/``. A doc that cites a renamed/removed ``t3`` command FAILs the lane (the
"no stale references" rule). The lane is wired into ``t3 eval all``.
"""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.eval.skill_command_lane import (
    build_command_registry,
    skill_command_validity_lane,
    validate_shipped_skill_commands,
)

pytestmark = pytest.mark.usefixtures("core_docs_only")


@pytest.fixture(scope="module", autouse=True)
def _registry_provider_registered() -> None:
    """Fill the registry seam the way the CLI does — by dispatching into ``t3 eval``.

    ``teatree.cli`` used to call ``register_command_registry_provider`` at its own
    import time, which is exactly what made the eval package a startup dependency;
    it now registers inside the lazy ``eval`` loader. Every RUNTIME route to
    ``build_command_registry`` is an ``eval`` subcommand, so the loader has always
    run by the time a lane executes — but a test that imports the lane directly has
    not been through it, and got a bare "provider not registered" RuntimeError per
    test. Whether it passed depended on some other test in the same shard having
    dispatched first.

    Driving the real dispatch rather than calling the private loader (or re-doing
    the registration here) keeps one copy of the wiring and makes this fixture fail
    loudly if that route ever stops filling the seam.
    """
    result = CliRunner().invoke(app, ["eval", "--help"])
    assert result.exit_code == 0, result.output


class TestLiveRegistry:
    def test_registry_contains_known_paths_and_groups(self) -> None:
        valid, groups, options = build_command_registry()
        assert "t3 eval coverage" in valid
        assert "t3 loop" in groups
        assert "t3 loop status" in valid
        assert "t3 loop status" not in groups  # status is a leaf
        assert "--help" in options["t3 loop status"]

    def test_bogus_command_absent_from_registry(self) -> None:
        valid, _, _ = build_command_registry()
        assert "t3 frobnicate" not in valid


class TestShippedCorpus:
    def test_shipped_repo_docs_all_resolve(self) -> None:
        report = validate_shipped_skill_commands()
        assert report.ok, report.render_text()
        assert report.checked > 0  # the lane is not vacuous — it checked real commands

    def test_lane_catches_a_planted_stale_command(self, tmp_path: Path) -> None:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs/BLUEPRINT.md").write_text("Run `t3 frobnicate`.\n", encoding="utf-8")
        report = validate_shipped_skill_commands(repo_root=tmp_path)
        assert not report.ok
        assert report.violations[0].command == "t3 frobnicate"

    def test_lane_catches_a_restated_flag_the_live_command_does_not_take(self, tmp_path: Path) -> None:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs/BLUEPRINT.md").write_text(
            "Run `t3 eval skill-command-validity --format json --frobnicate`, never "
            "`t3 eval skill-command-validity --format json -- --passed-through`.\n",
            encoding="utf-8",
        )

        report = validate_shipped_skill_commands(repo_root=tmp_path)

        assert report.checked == 2
        assert [(violation.command, violation.stale_flags) for violation in report.violations] == [
            ("t3 eval skill-command-validity --format json --frobnicate", ("--frobnicate",))
        ]
        assert "restates --frobnicate" in report.render_text()


class TestLaneResult:
    def test_clean_corpus_is_a_passing_model_free_lane(self) -> None:
        lane = skill_command_validity_lane(validate_shipped_skill_commands())
        assert lane.name == "skill-command-validity"
        assert lane.cost == "model-free"
        assert lane.passed is True
        assert lane.skipped is False

    def test_violation_makes_the_lane_fail(self, tmp_path: Path) -> None:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs/BLUEPRINT.md").write_text("`t3 frobnicate`\n", encoding="utf-8")
        lane = skill_command_validity_lane(validate_shipped_skill_commands(repo_root=tmp_path))
        assert lane.passed is False


class TestStandaloneCommand:
    def test_skill_command_validity_subcommand_passes_on_clean_corpus(self) -> None:
        result = CliRunner().invoke(app, ["eval", "skill-command-validity"])
        assert result.exit_code == 0, result.output
        assert "skill-command-validity" in result.output or "resolve" in result.output

    def test_json_format_is_accepted(self) -> None:
        result = CliRunner().invoke(app, ["eval", "skill-command-validity", "--format", "json"])
        assert result.exit_code == 0, result.output
        assert '"ok"' in result.output
