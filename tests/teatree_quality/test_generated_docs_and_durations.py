"""The generated docs come from their generators and hooks, left-out generators stay out, durations have one home.

Each generator is run by a hook and, where it has one, judged by its drift check.
"""

import ast
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from teatree.cli import command_tree
from teatree.quality.durations_file import DURATIONS_PATH
from teatree.quality.pytest_selection import (
    LOCAL_DIRECTORY_BUDGET_SECONDS,
    SelectionContext,
    oversized_selection_refusal,
)
from teatree.utils.prek_config import parsed_config, root_config

REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Generator:
    script: str
    hook: str
    pages: tuple[str, ...]
    check: str = ""
    check_hook: str = ""


GENERATORS = (
    Generator(
        "scripts/hooks/generate_fsm_diagrams.py",
        "generate-fsm-diagrams",
        (
            "docs/generated/diagrams/worktree-lifecycle.md",
            "docs/generated/diagrams/pull-request-lifecycle.md",
            "docs/generated/diagrams/ticket-lifecycle.md",
        ),
        "scripts/hooks/check_fsm_diagrams_sync.py",
        "fsm-diagrams-sync",
    ),
    Generator(
        "scripts/hooks/generate_antipattern_catalog.py",
        "generate-antipattern-catalog",
        ("docs/generated/antipattern-catalog.md",),
        "scripts/hooks/check_antipattern_catalog_sync.py",
        "antipattern-catalog-sync",
    ),
    Generator(
        "scripts/hooks/generate_doc_inventories.py",
        "generate-doc-inventories",
        tuple(
            f"docs/generated/{slug}.md"
            for slug in (
                "package-map",
                "agent-roster",
                "lifecycle-states",
                "loop-roster",
                "settings-reference",
                "command-front-doors",
                "hook-gates",
                "mcp-tools",
            )
        ),
        "scripts/hooks/check_doc_inventories_sync.py",
        "doc-inventories-sync",
    ),
    Generator(
        "scripts/hooks/generate_cli_reference.py",
        "generate-cli-reference",
        ("docs/generated/cli-reference.md",),
        "scripts/hooks/check_cli_reference_sync.py",
        "cli-reference-sync",
    ),
    Generator(
        "scripts/hooks/generate_cli_output_snapshot.py",
        "generate-cli-output-snapshot",
        ("docs/generated/cli/representative-output.md",),
    ),
    Generator(
        "scripts/hooks/generate_management_commands_doc.py",
        "generate-management-commands-doc",
        ("docs/generated/management-commands.md",),
    ),
    Generator("scripts/hooks/update_dependency_graph.py", "dependency-graph", ("docs/dependency-graph.md",)),
)
#: Left out on purpose: the overlay extension points, a second skills catalogue beside docs/skills-and-loops.md,
#: a second dashboard snapshot beside the board snapshot of teatree.dash, a skill-delegation page of hand-kept lists,
#: and management commands that were a second entry to a generator script.
LEFT_OUT = (
    "src/teatree/core/management/commands/generate_overlay_docs.py",
    "src/teatree/core/management/commands/generate_skill_catalogue.py",
    "src/teatree/core/management/commands/generate_skill_docs.py",
    "src/teatree/core/management/commands/generate_management_commands_doc.py",
    "src/teatree/core/management/commands/generate_all_docs.py",
    "src/teatree/core/evidence/doc_render.py",
    "docs/generated/skill-delegation-matrix.md",
    "docs/generated/management-commands.json",
    "src/teatree/core/factory/dashboard_snapshot.py",
    "scripts/hooks/generate_dashboard_snapshot.py",
    "docs/generated/overlay-extension-points.md",
    "docs/generated/overlay-extension-points.json",
    "docs/generated/skills-catalogue.md",
    "docs/generated/dashboard",
)
PER_TEST_DURATIONS = "." + "_".join(("test", "durations"))


def _hooks() -> dict[str, dict]:
    config = root_config(REPO)
    assert config is not None
    repos = parsed_config(config.name, config.read_text(encoding="utf-8"))["repos"]
    return {hook["id"]: hook for repo in repos for hook in repo.get("hooks", [])}


def _tracked() -> list[str]:
    listing = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [path for path in listing.split("\0") if path]


@pytest.mark.parametrize("generator", GENERATORS, ids=lambda generator: generator.hook)
def test_a_hook_runs_the_generator_and_its_drift_check(generator: Generator) -> None:
    hooks = _hooks()

    assert generator.script in hooks[generator.hook]["entry"]
    assert (REPO / generator.script).is_file()
    if generator.check:
        assert generator.check in hooks[generator.check_hook]["entry"]
        assert (REPO / generator.check).is_file()


@pytest.mark.parametrize("generator", GENERATORS, ids=lambda generator: generator.hook)
def test_the_generated_pages_are_committed(generator: Generator) -> None:
    tracked = set(_tracked())

    assert [page for page in generator.pages if page not in tracked] == []


def test_every_committed_generated_page_has_its_generator() -> None:
    claimed = {page for generator in GENERATORS for page in generator.pages}

    assert [path for path in _tracked() if path.startswith("docs/generated/") and path not in claimed] == []


def test_the_generated_pages_merge_through_the_generated_driver() -> None:
    attributes = (REPO / ".gitattributes").read_text(encoding="utf-8")

    assert "docs/generated/** merge=generated" in attributes.splitlines()
    assert (REPO / "scripts/hooks/git_merge_generated.py").is_file()


@pytest.mark.parametrize("path", LEFT_OUT)
def test_a_left_out_generator_or_page_stays_out(path: str) -> None:
    assert not (REPO / path).exists()


def test_the_per_test_durations_file_is_gone() -> None:
    assert not (REPO / "dev" / PER_TEST_DURATIONS).exists()


def test_no_file_spells_the_removed_per_test_file() -> None:
    tracked = _tracked()
    spelling = [
        path
        for path in tracked
        if path
        and path != "tests/teatree_quality/test_generated_docs_and_durations.py"
        and (REPO / path).is_file()
        and PER_TEST_DURATIONS in (REPO / path).read_text(encoding="utf-8", errors="ignore")
    ]
    assert not spelling


def test_the_recorded_durations_still_refuse_an_oversized_local_directory() -> None:
    context = SelectionContext(root=REPO, sharded=False, invocation_dir=REPO)

    refusal = oversized_selection_refusal(["tests/teatree_core"], context=context)

    assert f"above the {LOCAL_DIRECTORY_BUDGET_SECONDS}s budget" in refusal


def test_the_durations_home_is_the_file_the_ci_shards_are_dealt_from() -> None:
    assert Path("dev/test_durations.json") == DURATIONS_PATH
    assert (REPO / DURATIONS_PATH).is_file()


def _owns_duration_reads(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    if "--durations-path" in source:
        return True
    if path.suffix == ".sh":
        return DURATIONS_PATH.name in source
    if "DURATIONS_PATH" not in source and DURATIONS_PATH.name not in source:
        return False
    return any(
        (isinstance(node, ast.Attribute) and node.attr in {"load", "loads"})
        or (isinstance(node, ast.alias) and node.name in {"load", "loads"})
        or (isinstance(node, ast.Constant) and node.value in {DURATIONS_PATH.name, DURATIONS_PATH.as_posix()})
        for node in ast.walk(ast.parse(source))
    )


def test_recorded_durations_have_one_reader_in_the_production_tree() -> None:
    home = REPO / "src/teatree/quality/durations_file.py"
    assert [
        path.relative_to(REPO).as_posix()
        for root in ("src", "scripts", "dev", "hooks")
        for path in (REPO / root).rglob("*")
        if path.suffix in {".py", ".sh"} and path != home and _owns_duration_reads(path)
    ] == []


def test_the_command_tree_carries_the_registry_and_the_deterministic_renderer() -> None:
    renderer = {"build_cli_reference_from_app", "render_cli_reference_deterministic", "render_help_blocks"}
    registry = {"command_paths", "command_groups", "command_catalogue"}

    assert renderer | registry <= set(vars(command_tree))
