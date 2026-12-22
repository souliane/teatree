"""Branches CI doesn't exercise without explicit help.

These tests force code paths that locally take a different branch than they
do in a fresh CI checkout (worktree ``.git`` pointer files, having multiple
registered overlays). Without these the project's coverage floor passes locally but slips in CI — the kind of
drift the coverage guardrail (``tests/test_coverage_floor_guard.py``) is
designed to prevent, but only if the targeted branches are reachable from
the test suite at all.
"""

import subprocess
from operator import itemgetter
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest


@pytest.fixture
def _routed_forge_cli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host-CLI mechanics isolated from owning-overlay route discovery."""
    monkeypatch.setattr(
        "teatree.core.worktree.branch_classification.gitlab_cli_env",
        lambda _repo: {"GITLAB_TOKEN": "routed"},
    )


class TestRegisterOverlayCommandsAllowlistFilter:
    """``register_overlay_commands`` skips entries outside the allowlist.

    CI installs only ``t3-teatree``, so without an injected second entry the
    allowlist-filter branch (``continue``) is never reached.
    """

    def test_skips_entries_not_in_allowlist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.cli import register_overlay_commands
        from teatree.config import OverlayEntry

        keep = OverlayEntry(name="t3-teatree", overlay_class="")
        drop = OverlayEntry(name="t3-other-fake", overlay_class="")

        with (
            patch("teatree.config.discover_overlays", return_value=[keep, drop]),
            patch("teatree.config.discover_active_overlay", return_value=None),
            patch("teatree.cli.OverlayAppBuilder") as mock_builder,
            patch("teatree.cli.app.add_typer") as mock_add,
            # Isolate from earlier tests that registered the ``teatree`` group on
            # the module-level ``app`` — the idempotence guard would skip it.
            patch("teatree.cli.app.registered_groups", []),
        ):
            register_overlay_commands(allowlist={"t3-teatree"})
            registered_names = [call.kwargs.get("name") or call.args[1] for call in mock_add.call_args_list]
            assert "teatree" in registered_names
            assert "other-fake" not in registered_names
            assert mock_builder.call_count == 1


class TestInferOverlayFromIssueUrl:
    """``Ticket._infer_overlay`` maps URL → overlay via ``get_workspace_repos()``.

    The match-and-return branch needs an overlay whose
    ``get_workspace_repos()`` result contains a substring of ``issue_url``.
    """

    def test_returns_overlay_name_when_repo_slug_matches_url(self) -> None:
        from teatree.core.models.ticket import Ticket

        class _Overlay:
            config = None

            def get_workspace_repos(self) -> list[str]:
                return ["example/widgets"]

        ticket = Ticket(issue_url="https://gitlab.com/example/widgets/-/issues/3")
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"widgets": _Overlay()}):
            assert ticket._infer_overlay() == "widgets"

    def test_returns_empty_when_no_repo_slug_matches(self) -> None:
        from teatree.core.models.ticket import Ticket

        class _Overlay:
            config = None

            def get_workspace_repos(self) -> list[str]:
                return ["acme/other"]

        ticket = Ticket(issue_url="https://gitlab.com/example/widgets/-/issues/3")
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"x": _Overlay()}):
            assert ticket._infer_overlay() == ""


@pytest.mark.usefixtures("_routed_forge_cli_env")
class TestProbeHostCliEmptyResults:
    """``probe_host_cli`` short-circuits on empty / ``[]`` stdout — line 166."""

    def test_returns_empty_string_when_stdout_is_empty(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("sha")) == ""

    def test_returns_empty_string_when_stdout_is_bracket_pair(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("sha")) == ""


class TestProbeHostCliRunsOnlyGlab:
    def test_a_command_for_another_forge_cli_is_never_run(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(branch_classification, "run_allowed_to_fail") as run_mock:
            assert branch_classification.probe_host_cli(["gh", "pr"], "/tmp", itemgetter("oid")) == ""

        run_mock.assert_not_called()


@pytest.mark.usefixtures("_routed_forge_cli_env")
class TestProbeHostCliTimeout:
    """``probe_host_cli`` bounds the host CLI and fails safe on expiry.

    A hung ``glab`` must not block ``clean-all`` or the loop tick. The
    ``timeout`` is forwarded to ``run_allowed_to_fail`` (and thus
    ``subprocess.run``); when it expires the ``TimeoutExpired`` is swallowed and
    ``""`` (fail-safe "skip") is returned, so a timeout never yields a positive
    merged signal.
    """

    def test_returns_empty_string_when_subprocess_times_out(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            side_effect=subprocess.TimeoutExpired(cmd=["glab", "mr"], timeout=30.0),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid")) == ""

    def test_returns_empty_string_when_real_subprocess_run_times_out(self) -> None:
        from teatree.core.worktree import branch_classification

        # Patch the actual subprocess.run reached through run_allowed_to_fail so
        # the fail-safe is exercised against the real probe + wrapper, not a
        # shallow stub of the wrapper itself.
        with patch(
            "teatree.utils.run.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["glab", "mr"], timeout=5.0),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid"), timeout=5.0) == ""

    def test_forwards_timeout_to_run_allowed_to_fail(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
        ) as run_mock:
            branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid"), timeout=12.5)

        assert run_mock.call_args.kwargs["timeout"] == pytest.approx(12.5)

    def test_defaults_timeout_to_thirty_seconds(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""),
        ) as run_mock:
            branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid"))

        assert run_mock.call_args.kwargs["timeout"] == pytest.approx(30.0)


@pytest.mark.usefixtures("_routed_forge_cli_env")
class TestProbeHostCliFailSafePaths:
    """The non-timeout failure/success paths still resolve correctly."""

    def test_returns_empty_string_when_binary_is_missing(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(branch_classification, "run_allowed_to_fail", side_effect=OSError("no glab")):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid")) == ""

    def test_returns_empty_string_on_malformed_json(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout="not json", stderr=""),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", itemgetter("oid")) == ""

    def test_extracts_value_on_happy_path(self) -> None:
        from teatree.core.worktree import branch_classification

        with patch.object(
            branch_classification,
            "run_allowed_to_fail",
            return_value=CompletedProcess(args=[], returncode=0, stdout='[{"oid": "abc123"}]', stderr=""),
        ):
            assert branch_classification.probe_host_cli(["glab", "mr"], "/tmp", lambda data: data[0]["oid"]) == "abc123"


class TestCandidatePathsResolveSymlinks:
    def test_a_symlinked_path_matches_its_target_spelling(self, tmp_path: Path) -> None:
        from teatree.core.worktree import worktree_paths

        target = tmp_path / "real"
        target.mkdir()
        link = tmp_path / "link"
        link.symlink_to(target, target_is_directory=True)

        out = worktree_paths._candidate_paths(str(link))

        assert str(link) in out
        assert str(target.resolve()) in out
