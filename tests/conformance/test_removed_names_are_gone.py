"""No tracked file names a removed check or switch, no markdown names a retired setting, and no
declaration brings back a removed loop.
"""

import re
from pathlib import Path

import pytest

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS, RETIRED_CONFIG_SETTINGS
from teatree.config.seed_defaults import shipped_seed_table
from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from teatree.loops.preset_seed import default_preset_specs
from teatree.loops.registry import iter_loops
from teatree.personal_actions import RiskyAction
from teatree.utils.run import run_allowed_to_fail, run_checked

REPO_ROOT = Path(__file__).resolve().parents[2]

REMOVED_CHECK_NAMES = (
    r"no_self_reviewer_assign|self_reviewer_assign|no-self-reviewer-assign"
    r"|orchestrator_boundary_agent|orchestrator_delegation|orchestrator-delegation"
    r"|plan_edit|plan-edit|single_branch_repo|single-branch-repo|forced_repro|forced-repro"
    r"|visible_plan|visible-plan"
)
#: Run pods are the only way an agent runs: the switch for another way, and what only served it.
REMOVED_RUN_PLACE_NAMES = (
    r"FACTORY_AGENT_SANDBOX|sandbox_required|run_pods_refusal|run_limit_problem|components/run-pods"
)
RETIRED_MARKER = "visible-plan-ok"
CHECK_HISTORY = (
    ":!src/teatree/config/declared_keys.txt",
    ":!src/teatree/config/known_settings.py",
    ":!src/teatree/core/migrations",
    ":!src/teatree/ops/migrations",
    ":!tests/conformance/test_removed_names_are_gone.py",
    ":!docs/ci-cost/cache.json",
    ":!dev/test_durations.json",
    ":!ci/overlay_test_durations.json",
    ":!tests/fixtures/moved/deployed_stored_names.toml",
)
RETIRED_WITH_A_LIVE_NAMESAKE = frozenset(
    {
        "branch_prefix",
        "issue_implementer_max_concurrent",
        "slack_user_id",
        "slack_user_channel",
        "target_branch",
        "workspace_dir",
        "user_identity_aliases",
        "self_forge_identities",
    }
)
LIVE_NAMESAKES_OF_ONE_WORD_KEYS = frozenset({"mode", "wip", "loops"})
REMOVED_LOOP = "devops_thread"


def tracked_hits(repo: Path, pattern: str, pathspecs: tuple[str, ...]) -> list[str]:
    found = run_allowed_to_fail(
        ["git", "grep", "-n", "-I", "-E", pattern, "--", *pathspecs], expected_codes=(0, 1), cwd=repo
    )
    return found.stdout.splitlines()


def declared_names_of_the_removed_loop() -> list[str]:
    presets = default_preset_specs()
    declared = (
        *(loop.name for loop in iter_loops()),
        *shipped_seed_table("loops"),
        *(loop for preset in presets for loop in preset.entries),
        *(action for preset in presets for action in preset.allowed_actions),
        *(action.name for action in COLLEAGUE_ACTIONS),
        *RiskyAction,
        *ALL_KNOWN_CONFIG_SETTINGS,
    )
    return sorted({name for name in declared if name.startswith(REMOVED_LOOP)})


def removed_check_hits(repo: Path, pathspecs: tuple[str, ...]) -> list[str]:
    return [
        line
        for line in tracked_hits(repo, REMOVED_CHECK_NAMES, pathspecs)
        if re.search(REMOVED_CHECK_NAMES, line.split(":", 2)[2].replace(RETIRED_MARKER, ""))
    ]


def retired_keys_named_in_prose() -> list[str]:
    return sorted(key for key in RETIRED_CONFIG_SETTINGS if "_" in key and key not in RETIRED_WITH_A_LIVE_NAMESAKE)


def retired_one_word_keys() -> list[str]:
    return sorted(
        key for key in RETIRED_CONFIG_SETTINGS if "_" not in key and key not in LIVE_NAMESAKES_OF_ONE_WORD_KEYS
    )


def markdown_hits(repo: Path, keys: list[str], *, quoted: bool = False) -> list[str]:
    names = "|".join(map(re.escape, keys))
    pattern = f"`({names})`" if quoted else f"({names})"
    # git grep reads no \\b on every platform, so the word boundary is judged here.
    word = re.compile(pattern if quoted else rf"\b{pattern}\b")
    return [
        line
        for line in tracked_hits(repo, pattern, ("*.md",))
        if ":RETIRED " not in line and word.search(line.split(":", 2)[2])
    ]


@pytest.fixture
def planted_repo(tmp_path: Path) -> Path:
    run_checked(["git", "init", "-q", "-b", "main"], cwd=tmp_path)
    return tmp_path


def commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    run_checked(["git", "add", name], cwd=repo)


def test_no_tracked_file_names_a_removed_check() -> None:
    assert removed_check_hits(REPO_ROOT, (".", *CHECK_HISTORY)) == []


def test_no_loop_preset_cell_action_or_setting_of_the_removed_loop_is_declared() -> None:
    assert declared_names_of_the_removed_loop() == []


def test_no_tracked_file_names_a_second_place_for_an_agent_run() -> None:
    assert tracked_hits(REPO_ROOT, REMOVED_RUN_PLACE_NAMES, (".", *CHECK_HISTORY)) == []


def test_a_planted_removed_run_place_name_is_found(planted_repo: Path) -> None:
    commit(planted_repo, "worker.sh", "export FACTORY_AGENT_SANDBOX=required\n")

    assert tracked_hits(planted_repo, REMOVED_RUN_PLACE_NAMES, (".",)) == [
        "worker.sh:1:export FACTORY_AGENT_SANDBOX=required"
    ]


def test_a_planted_removed_check_name_is_found(planted_repo: Path) -> None:
    commit(planted_repo, "gate.py", "GATE = 'orchestrator_delegation_gate'\n")
    commit(planted_repo, "notes.md", "the visible-plan-ok marker is retired\n")

    assert removed_check_hits(planted_repo, (".",)) == ["gate.py:1:GATE = 'orchestrator_delegation_gate'"]


def test_no_markdown_names_a_retired_setting() -> None:
    assert markdown_hits(REPO_ROOT, retired_keys_named_in_prose()) == []


def test_a_planted_retired_key_in_markdown_is_found_but_its_retired_line_is_not(planted_repo: Path) -> None:
    commit(planted_repo, "guide.md", "Set `disk_warn_free_gb` to tune it.\nRETIRED disk_crit_free_gb\n")

    assert markdown_hits(planted_repo, ["disk_warn_free_gb", "disk_crit_free_gb"]) == [
        "guide.md:1:Set `disk_warn_free_gb` to tune it."
    ]


def test_the_retired_key_set_this_walk_reads_is_not_empty() -> None:
    assert len(retired_keys_named_in_prose()) > 100


def test_no_markdown_backticks_a_retired_one_word_setting() -> None:
    assert markdown_hits(REPO_ROOT, retired_one_word_keys(), quoted=True) == []


def test_a_planted_backticked_one_word_key_is_found_but_plain_prose_and_a_namesake_are_not(planted_repo: Path) -> None:
    commit(planted_repo, "guide.md", "the `autonomy` dial\nfull autonomy in prose\nthe `mode` skill\n")

    assert markdown_hits(planted_repo, ["autonomy"], quoted=True) == ["guide.md:1:the `autonomy` dial"]


def test_the_one_word_keys_this_walk_reads_are_the_retired_ones_without_a_live_namesake() -> None:
    assert retired_one_word_keys() == ["autoload", "autonomy", "contribute", "speak", "timeouts"]
