import re
import tokenize
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import (
    UnknownHarnessError,
    registered_harness_names,
    resolve_harness_spec,
    select_harness,
)
from teatree.config import get_effective_settings
from teatree.config.agent_spawn import resolve_agent_config
from teatree.deploy_layout import BASE_DOCKERFILE
from teatree.loop.scanner_factories import _self_pr_review_scanner_for
from teatree.loop.scanners import ClaudeSelfPrReviewScanner
from tests._ci_workflows import REPO_ROOT
from tests._control_store import bound_control_store
from tests._followup_forge_kit import backend_over, overlay_following

LANE_WORD = re.compile(r"[\w./:~@-]*codex[\w./:~@-]*", re.IGNORECASE)
SCANNED = ("src", "hooks", "deploy", "ci", ".gitlab-ci.yml", ".codex-plugin")
SKIPPED_DIRS = frozenset({"migrations", "__pycache__", "node_modules", ".venv"})
PYTHON_TOKENS = frozenset({tokenize.NAME, tokenize.STRING, tokenize.COMMENT, tokenize.FSTRING_MIDDLE})

# The self-PR review claim keeps the table and constraint it was created under; renaming either is a schema change.
KEPT_CLAIM_NAMES = ("teatree_codex_review_marker", "uniq_codexreviewmarker_slug_pr_sha")
# Old Codex runtime caches are still on the boxes; dropping the entry would leave them unreclaimable.
RUNTIME_CACHE = frozenset({"~/.cache/codex-runtimes"})
# The removal ledger names the tests the squash dropped, by the names they had.
REMOVAL_LEDGER = "ci/test-removals/factory/1027-feat-the-control-database-moves-to-postgresql.tsv"
REMOVED_CODEX_TESTS = frozenset(
    {
        "tests/teatree_core/test_rename_codex_review_marker_migration.py",
        "TestAgentSkillRouteMigration::test_credential_backed_e2e_work_never_receives_the_codex_store",
        "TestMoveAgentSkillRoutesToGlobal::test_the_cold_reader_routes_review_to_codex_then_claude_globally_and_for_the_overlay",
    }
)
# An attended Codex CLI session still sets this marker, and it must never read as the owner's own terminal.
ATTENDED_SESSION_MARKER = frozenset({"CODEX_THREAD_ID"})
# The Codex plugin a laptop installs: the skills and the remote MCP entry, never a lane the factory runs.
CODEX_PLUGIN_MANIFESTS = frozenset({".codex-plugin/plugin.json", ".codex-plugin/mcp.json"})
CODEX_PLUGIN_PROSE: Mapping[str, tuple[str, ...]] = {
    "AGENTS.md": ("the Claude Code or Codex plugin",),
    "README.md": ("the same plugin for Codex is in [Codex](docs/plugins.md#codex)",),
    "docs/plugins.md": (
        "the Claude Code and Codex plugins",
        "### Codex",
        "a Codex marketplace",
        "`.codex-plugin/plugin.json`",
        "`.codex-plugin/mcp.json`",
        "as Codex's `http_headers_helper`",
        "Codex has no plugin option",
        "your own Codex configuration",
        "codex plugin marketplace add",
        "codex plugin add t3@example-factory",
        "`codex mcp list`",
        "Codex reads the plugin's",
        "Claude Code or Codex on your laptop",
        "leftover Codex helper processes",
    ),
}
# Review text: the self-review takes one cold pass, and nothing asks for a second model family.
PROSE_SCANNED = (
    "skills",
    "agents",
    "AGENTS.md",
    "docs/ci.md",
    "CLAUDE.md",
    "README.md",
    "docs/plugins.md",
)
SECOND_FAMILY_ASK = re.compile(
    r"model[- ]famil|other than the author|second pass on|single-model run|cross-model|second[- ]model", re.IGNORECASE
)
PROSE_KEPT: Mapping[str, tuple[str, ...]] = {
    # Who may approve a merge request, not a reviewing model.
    "skills/rules/references/on-behalf-posting.md": ("by a person other than the author",),
    **CODEX_PLUGIN_PROSE,
}
ALLOWED: Mapping[str, frozenset[str]] = {
    ".codex-plugin/plugin.json": frozenset({"./.codex-plugin/mcp.json"}),
    # A change to the plugin's manifests runs the test shards that read them.
    ".gitlab-ci.yml": frozenset({".codex-plugin/"}),
    "src/teatree/core/management/commands/owner_action_auth.py": ATTENDED_SESSION_MARKER,
    REMOVAL_LEDGER: REMOVED_CODEX_TESTS,
    "src/teatree/loop/mechanical_resources.py": RUNTIME_CACHE,
}


def _tokens(path: Path, text: str) -> Iterator[tuple[int, str]]:
    if path.suffix != ".py":
        yield from enumerate(text.splitlines(), start=1)
        return
    with path.open("rb") as handle:
        for token in tokenize.tokenize(handle.readline):
            if token.type in PYTHON_TOKENS:
                yield token.start[0], token.string


def _scanned_files(root: Path, entries: tuple[str, ...] = SCANNED) -> Iterator[Path]:
    for entry in entries:
        start = root / entry
        candidates = [start] if start.is_file() else sorted(start.rglob("*")) if start.is_dir() else []
        for path in candidates:
            if path.is_file() and not SKIPPED_DIRS & set(path.relative_to(root).parts):
                yield path


def _is_lane_word(token: str) -> bool:
    remaining = token
    for kept in KEPT_CLAIM_NAMES:
        remaining = remaining.replace(kept, "")
    return "codex" in remaining.lower()


def lane_names_in(root: Path) -> list[str]:
    found: list[str] = []
    for path in _scanned_files(root):
        relative = path.relative_to(root).as_posix()
        allowed = ALLOWED.get(relative, frozenset())
        if _is_lane_word(relative) and relative not in CODEX_PLUGIN_MANIFESTS:
            found.append(f"{relative}: the file name")
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line, chunk in _tokens(path, text):
            found.extend(
                f"{relative}:{line}: {word}"
                for word in LANE_WORD.findall(chunk)
                if _is_lane_word(word) and word not in allowed
            )
    return found


def second_family_asks_in(root: Path) -> list[str]:
    found: list[str] = []
    for path in _scanned_files(root, PROSE_SCANNED):
        relative = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line, raw in enumerate(text.splitlines(), start=1):
            chunk = raw
            for kept in PROSE_KEPT.get(relative, ()):
                chunk = chunk.replace(kept, "")
            if "codex" in chunk.lower() or SECOND_FAMILY_ASK.search(chunk):
                found.append(f"{relative}:{line}: {chunk.strip()[:160]}")
    return found


def test_no_codex_lane_name_is_left_in_code() -> None:
    assert lane_names_in(REPO_ROOT) == []


def test_no_review_text_asks_for_another_model_family() -> None:
    assert second_family_asks_in(REPO_ROOT) == []


@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("skills/x/SKILL.md", "Each also gets a second pass on a model family other than the author's.\n"),
        ("agents/reviewer.md", "Run `/codex-review` before the merge.\n"),
        ("AGENTS.md", "A cross-model review gates every skill.\n"),
        ("docs/plugins.md", "codex plugin add another-plugin\n"),
        ("README.md", "What each hook and the Codex plugin do is in docs/plugins.md.\n"),
    ],
)
def test_the_prose_scan_reports_a_planted_ask(tmp_path: Path, relative: str, content: str) -> None:
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    assert second_family_asks_in(tmp_path)


@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("src/pkg/planted_codex_helper.py", "VALUE = 1\n"),
        ("src/pkg/mod.py", "def codex_launcher() -> None: ...\n"),
        ("src/pkg/mod.py", "NAME = 'codex_app_server'\n"),
        ("src/pkg/mod.py", "# a comment about Codex\n"),
        (BASE_DOCKERFILE, "RUN npm install -g @openai/codex@1.0.0\n"),
        (".codex-plugin/plugin.json", '{"name": "t3", "command": "codex-app-server"}\n'),
    ],
)
def test_the_scan_reports_a_planted_name(tmp_path: Path, relative: str, content: str) -> None:
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text(content, encoding="utf-8")

    assert lane_names_in(tmp_path)


def test_the_scan_spares_the_claim_row_names_and_migrations(tmp_path: Path) -> None:
    (tmp_path / "src/pkg/migrations").mkdir(parents=True)
    (tmp_path / "src/pkg/migrations/0001_codex.py").write_text("NAME = 'codex_app_server'\n", encoding="utf-8")
    (tmp_path / "src/pkg/mod.py").write_text(
        'TABLE = "teatree_codex_review_marker"\nCONSTRAINT = "uniq_codexreviewmarker_slug_pr_sha"\n', encoding="utf-8"
    )

    assert lane_names_in(tmp_path) == []


def _plant_stored_settings(case: TestCase, rows: Mapping[str, object]) -> None:
    bound_control_store(case).set_settings(dict(rows))


class TestClaudeIsTheOnlyAgentLane(TestCase):
    def test_no_second_harness_is_registered(self) -> None:
        assert "claude_sdk" in registered_harness_names()
        assert not [name for name in registered_harness_names() if "codex" in name]
        with pytest.raises(UnknownHarnessError):
            resolve_harness_spec("codex_app_server")

    def test_a_stored_route_naming_the_removed_harness_falls_through_to_claude(self) -> None:
        selection = select_harness(["codex_app_server", "claude_sdk"], HarnessBuildContext())

        assert selection.spec.name == "claude_sdk"
        assert [(rejection.name, rejection.reason) for rejection in selection.rejected] == [
            ("codex_app_server", "not registered")
        ]

    def test_stored_rows_for_removed_settings_do_not_break_settings_load(self) -> None:
        _plant_stored_settings(
            self,
            {
                "pr_review_backend": "codex",
                "review_backend_cooldown_hours": 6,
                "harness_skill_exclusions": ["codex:retired-skill", "claude-code:kept-skill"],
                "agent_skill_models": {
                    "code": [
                        {"harness": "codex_app_server", "model": "gpt-6.1-sol"},
                        {"harness": "claude_sdk", "model": "claude-opus-5-5"},
                    ]
                },
            },
        )

        get_effective_settings(None)
        routes = resolve_agent_config().skill_models["code"]

        assert [candidate.harness for candidate in routes][-1] == "claude_sdk"

    def test_a_stored_codex_review_pin_still_builds_the_claude_self_pr_scanner(self) -> None:
        _plant_stored_settings(self, {"pr_review_backend": "codex"})

        scanner = _self_pr_review_scanner_for(backend_over(overlay_following("acme/app")))

        assert isinstance(scanner, ClaudeSelfPrReviewScanner)
