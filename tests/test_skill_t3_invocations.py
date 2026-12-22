"""Tier-1 (gstack): backticked ``t3 …`` in a repo doc must resolve.

Every such invocation is checked against the live typer command tree. Free,
<2s, no LLM: catches a renamed/removed subcommand cited in prose on every
CI run instead of misleading an agent at runtime. ``command_paths`` is the
shared SSOT.

The corpus is every human-authored doc (:data:`DOC_GLOBS`) — the skills tree,
the ``agents/*.md`` role briefs, ``BLUEPRINT.md``, and ``docs/``. Widening it past
``skills/`` is what surfaced the batch: a BLUEPRINT operator instruction,
an agent brief, and several ``docs/`` pages all cited ``t3`` commands that do not
exist.

The parse + token-walk logic is PROMOTED into the
:mod:`teatree.eval.skill_command_validity` engine (the same chokepoint the
``t3 eval skill-command-validity`` lane runs) — this test only builds the live
registry and asserts the shipped corpus resolves through that engine, so the
regex and placeholder rules live in exactly one place.
"""

from pathlib import Path
from typing import ClassVar

import pytest

from teatree.cli import app, register_overlay_commands
from teatree.cli_reference import command_groups, command_options, command_paths
from teatree.eval.skill_command_validity import (
    ALLOWED_NON_RESOLVING,
    DEFAULT_REPO_ROOT,
    CommandOptions,
    citation_resolves,
    iter_backticked_t3_commands,
    resolve_command_path,
    validate_doc_commands,
)
from teatree.loop.scanners.backlog_sweep import DREAM_GAP_DIRECTIVE
from teatree.loops.dream.gap_attach import DISPOSITION_CRITERION, PLANNING_INTENT
from tests._factory_owned import is_factory_owned


@pytest.fixture(scope="module")
def tree() -> tuple[set[str], set[str]]:
    register_overlay_commands(allowlist={"t3-teatree"})
    return command_paths(app), command_groups(app)


@pytest.fixture(scope="module")
def options(tree: tuple[set[str], set[str]]) -> CommandOptions:
    return command_options(app)


class TestCommandPaths:
    def test_known_core_and_group_paths_present(self, tree: tuple[set[str], set[str]]) -> None:
        paths, groups = tree
        assert "t3 loop status" in paths
        assert "t3 loop" in paths
        assert "t3 loop" in groups  # loop is a group node
        assert "t3 loop status" not in groups  # status is a leaf

    def test_bogus_path_absent(self, tree: tuple[set[str], set[str]]) -> None:
        paths, _ = tree
        assert "t3 loop frobnicate" not in paths
        assert "t3 definitely not a command" not in paths


class TestResolvablePathHelper:
    """The promoted ``resolve_command_path`` engine drives the walk."""

    _valid: ClassVar[set[str]] = {
        "t3",
        "t3 teatree",
        "t3 teatree workspace",
        "t3 teatree workspace ticket",
        "t3 loop",
        "t3 loop status",
    }
    _groups: ClassVar[set[str]] = {"t3", "t3 teatree", "t3 teatree workspace", "t3 loop"}

    def test_strips_placeholders_and_flags(self) -> None:
        assert (
            resolve_command_path("t3 teatree workspace ticket <url>", self._valid, self._groups)
            == "t3 teatree workspace ticket"
        )
        assert resolve_command_path("t3 loop status --json", self._valid, self._groups) == "t3 loop status"

    def test_typoed_subcommand_of_a_group_is_drift(self) -> None:
        # `loop` is a group; `tickk` is not its child -> drift, even though
        # `t3 loop` is itself a valid prefix.
        assert resolve_command_path("t3 loop statuss --json", self._valid, self._groups) is None
        assert resolve_command_path("t3 loop frobnicate", self._valid, self._groups) is None

    def test_arg_after_a_leaf_is_not_drift(self) -> None:
        assert resolve_command_path("t3 loop status somearg", self._valid, self._groups) == "t3 loop status"


class TestRestatedFlags:
    _valid: ClassVar[set[str]] = {"t3", "t3 loop", "t3 loop status", "t3 run", "t3 run tests"}
    _groups: ClassVar[set[str]] = {"t3", "t3 loop", "t3 run"}
    _options: ClassVar[CommandOptions] = {
        "t3": frozenset({"--version"}),
        "t3 loop": frozenset(),
        "t3 loop status": frozenset({"--json", "--dry-run", "--no-dry-run"}),
        "t3 run": frozenset(),
        "t3 run tests": None,
    }

    def _resolves(self, citation: str) -> bool | None:
        return citation_resolves(citation, self._valid, self._groups, self._options)

    def test_a_flag_the_command_or_a_parent_group_takes_resolves(self) -> None:
        assert self._resolves("t3 loop status --json [--dry-run] --no-dry-run --help --version") is True

    def test_a_flag_no_command_on_the_path_takes_is_drift(self) -> None:
        assert self._resolves("t3 loop status --json --frobnicate=1") is False
        assert self._resolves("t3 loop status [--frobnicate]") is False

    def test_words_after_a_bare_double_dash_are_passed_through(self) -> None:
        assert self._resolves("t3 loop status --json -- --anything --at-all") is True

    def test_a_command_that_passes_unknown_options_on_takes_any_flag(self) -> None:
        assert self._resolves("t3 run tests --failed-first --lf") is True

    def test_a_placeholder_subcommand_leaves_the_flags_unjudged(self) -> None:
        assert self._resolves("t3 loop <sub> --json") is True
        assert self._resolves("t3 loop --json") is False


class TestDocInvocationsResolve:
    @pytest.mark.usefixtures("core_docs_only")
    def test_every_backticked_t3_command_in_the_repo_docs_resolves(
        self, tree: tuple[set[str], set[str]], options: CommandOptions
    ) -> None:
        paths, groups = tree
        report = validate_doc_commands(paths, groups, options, repo_root=DEFAULT_REPO_ROOT)
        assert report.ok, (
            "repo doc(s) cite t3 command(s) that do not resolve against the live "
            "typer tree (drift — rename/remove or fix the doc):\n" + report.render_text()
        )
        assert report.checked > 0

    def test_an_instance_command_under_t3_teatree_is_judged_on_its_own_flags(
        self, tree: tuple[set[str], set[str]], options: CommandOptions
    ) -> None:
        paths, groups = tree
        cited = "t3 teatree admin_approve <mr-url> --sha <full sha> --admin <handle>"
        assert citation_resolves(cited, paths, groups, options) is True
        assert citation_resolves("t3 teatree admin_approve <mr-url> --frobnicate", paths, groups, options) is False
        assert citation_resolves("t3 teatree events hooks --frobnicate", paths, groups, options) is False

    def test_validator_would_catch_a_planted_drifted_command(self, tree: tuple[set[str], set[str]]) -> None:
        paths, groups = tree
        assert resolve_command_path("t3 loop statuss --json", paths, groups) is None
        assert resolve_command_path("t3 workspace ticket <url>", paths, groups) is None


class TestGateIsAntiVacuousAgainstThePreFixDocs:
    """Each citation must go RED — a gate green against them guards nothing.

    Every entry is the exact string the doc carried before this change. They are
    replayed against the live registry, so the check keeps its teeth even after
    the docs are fixed and the shipped corpus is clean.
    """

    _DRIFTED_CITATIONS: ClassVar[tuple[str, ...]] = (
        "t3 loops enable outer_loop",
        "t3 <overlay> ticket update <ID> --extra auto_started=true",
        "t3 <overlay> start-ticket",
        "t3 <overlay> outer status|propose|history|tick",
        "t3 workspace doctor",
        "t3 workspace clean-all",
        "t3 availability away|autonomous-away|present|auto [--until ISO8601]",
        "t3 questions answer <id> <text>",
        "t3 pr create",
        "t3 ticket clear/merge",
        "t3 e2e external --repo <name>",
        "t3 <overlay> directive capture",
    )

    @pytest.mark.parametrize("citation", _DRIFTED_CITATIONS)
    def test_a_drifted_citation_does_not_resolve(
        self, citation: str, tree: tuple[set[str], set[str]], options: CommandOptions
    ) -> None:
        paths, groups = tree
        assert citation_resolves(citation, paths, groups, options) is False, (
            f"`{citation}` resolves, so the gate could not have caught it — the drift is unguarded"
        )

    @pytest.mark.parametrize("citation", _DRIFTED_CITATIONS)
    def test_a_drifted_citation_is_gone_from_the_shipped_docs(self, citation: str) -> None:
        planted = [
            md.relative_to(DEFAULT_REPO_ROOT).as_posix()
            for md in sorted(DEFAULT_REPO_ROOT.glob("**/*.md"))
            if _is_gated_doc(md) and f"`{citation}`" in md.read_text(encoding="utf-8")
        ]
        assert not planted, f"`{citation}` is still cited in {planted}"


def _is_gated_doc(md: Path) -> bool:
    rel = md.relative_to(DEFAULT_REPO_ROOT).as_posix()
    return rel.startswith(("docs/BLUEPRINT.md", "agents/", "docs/", "skills/")) and not is_factory_owned(md)


class TestAllowlistIsLive:
    def test_no_allowlist_entry_has_started_resolving(
        self, tree: tuple[set[str], set[str]], options: CommandOptions
    ) -> None:
        # Anti-rot: an exemption that now resolves is stale and must be deleted,
        # or it silently widens into cover for a future real drift.
        paths, groups = tree
        stale = [raw for raw in ALLOWED_NON_RESOLVING if citation_resolves(raw, paths, groups, options) is not False]
        assert not stale, f"allowlist entries now resolve and should be removed: {stale}"


class TestDreamGapInstructionsResolve:
    """Every ``t3`` command the dream-gap sweep hands an agent at runtime must exist.

    The sweep directive, the host's merge-blocking rubric criterion and the planning
    intent are built in code, not docs, so the doc lane never reads them.
    """

    def test_every_command_the_sweep_and_host_criterion_name_resolves(
        self, tree: tuple[set[str], set[str]], options: CommandOptions
    ) -> None:
        paths, groups = tree
        commands = [
            command
            for text in (DREAM_GAP_DIRECTIVE, DISPOSITION_CRITERION, PLANNING_INTENT)
            for command in iter_backticked_t3_commands(text)
        ]
        assert len(commands) >= 3
        unresolved = [command for command in commands if citation_resolves(command, paths, groups, options) is False]
        assert not unresolved, f"runtime instructions cite t3 commands that do not exist: {unresolved}"
