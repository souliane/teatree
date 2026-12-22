"""The documentation set is single, and its wording on plans, rule changes, eval budgets and egress matches the code."""

import re
from pathlib import Path

from teatree.core.models.directive import Directive
from teatree.deploy_layout import EGRESS_ALLOWLIST
from teatree.eval import cost_observation
from teatree.eval.skip_guard import MEASURED_NOTHING_EXIT_CODE
from teatree.utils.run import run_checked

REPO = Path(__file__).resolve().parents[2]
_RULE_TEXT = ("AGENTS.md", "CLAUDE.md", "docs/BLUEPRINT.md", "skills/**/*.md", "agents/*.md", "docs/blueprint/*.md")
_PLAN_FILE_INSTRUCTION = re.compile(
    r"(?i)\b(?:repository's plan location|(?:save|write|commit) (?:the|a|your) plan (?:to|in|under))"
)
_CI_EVAL_LANE = re.compile(
    r"(?i)\b(?:CI eval|eval[- ]CI|eval-gate|PR lane|weekly cron|weekly workflow|every workflow maps|CI selector"
    r"|CI run with parked legs|merged-artifact gate|metered CI leg|nightly's|heal lanes?|heal red|publish job)\b"
)
_WORKFLOW_RUNS_AN_EVAL = re.compile(r"\bt3 eval run\b|scripts/eval/")
_A_PASS_MINTS_A_TICKET = re.compile(r"(?i)\bmints (?:one|a single|1) (?:such )?(?:batch )?ticket")
_PACKAGE_INDEX_HOSTS = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org")
_EVAL_LANE_STOPS_ON_MONEY = re.compile(
    r"(?i)\b(?:scheduled|nightly|weekly) eval[^.\n]{0,80}\bstops?\b[^.\n]{0,80}\b(?:cap|budget|spend|usd|\$)"
)


def _tracked() -> list[str]:
    return [name for name in run_checked(["git", "-C", str(REPO), "ls-files", "-z"]).stdout.split("\0") if name]


def _rule_files() -> list[Path]:
    return sorted({path for pattern in _RULE_TEXT for path in REPO.glob(pattern) if path.is_file()})


def lines_matching(pattern: re.Pattern[str], files: list[Path]) -> list[str]:
    return [
        f"{path.relative_to(REPO)}:{number}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if pattern.search(line)
    ]


def test_there_is_one_readme_one_rule_set_one_blueprint_and_one_deploy_runbook() -> None:
    tracked = _tracked()
    top_level = sorted(name for name in tracked if "/" not in name and name.endswith(".md"))
    nav = (REPO / "mkdocs.yml").read_text(encoding="utf-8")

    assert top_level == ["AGENTS.md", "CLAUDE.md", "README.md"]
    assert [name for name in tracked if Path(name).name in {"AGENTS.md", "BLUEPRINT.md"}] == [
        "AGENTS.md",
        "docs/BLUEPRINT.md",
    ]
    assert [name for name in tracked if "runbook" in Path(name).name.casefold()] == []
    assert re.findall(r"(?im)^\s*- [^:\n]*deploy[^:\n]*: (\S+)$", nav) == ["deploy.md"]


def test_no_shipped_text_sends_a_plan_to_a_repository_file() -> None:
    assert lines_matching(_PLAN_FILE_INSTRUCTION, _rule_files()) == []
    assert "recorded on the ticket" in (REPO / "skills/writing-plans/SKILL.md").read_text(encoding="utf-8")
    assert "Never create a plan" in (REPO / "AGENTS.md").read_text(encoding="utf-8")


def test_the_plan_file_pattern_sees_such_an_instruction(tmp_path: Path) -> None:
    planted = tmp_path / "SKILL.md"
    planted.write_text("Use the repository's plan location when persistence is required.\nSave the plan to docs/.\n")

    assert len(_PLAN_FILE_INSTRUCTION.findall(planted.read_text(encoding="utf-8"))) == 2


def test_the_eval_budget_wording_describes_what_the_lane_does() -> None:
    blueprint = (REPO / "docs/BLUEPRINT.md").read_text(encoding="utf-8")
    tiers = next(line for line in blueprint.splitlines() if line.startswith("- **Eval tiers.**"))

    assert not _CI_EVAL_LANE.search(tiers)
    assert lines_matching(_EVAL_LANE_STOPS_ON_MONEY, _rule_files()) == []
    assert _EVAL_LANE_STOPS_ON_MONEY.search("The scheduled eval lane stops once the $20 cap is reached.")
    assert "T3_EVAL_SUITE_BUDGET_USD" in tiers
    assert "T3_EVAL_SUITE_BUDGET_USD" in Path(cost_observation.__file__).read_text(encoding="utf-8")
    assert f"exits {MEASURED_NOTHING_EXIT_CODE} as incomplete coverage" in tiers


def test_no_rule_text_describes_an_eval_lane_the_workflows_do_not_run() -> None:
    workflows = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))

    assert workflows
    assert [path.name for path in workflows if _WORKFLOW_RUNS_AN_EVAL.search(path.read_text(encoding="utf-8"))] == []
    assert lines_matching(_CI_EVAL_LANE, _rule_files()) == []
    assert "never in a CI job" in (REPO / "src/teatree/config/defaults.toml").read_text(encoding="utf-8")


def test_the_ci_eval_lane_pattern_sees_such_a_line() -> None:
    planted = "Live-model runs are trend signals; the CI eval lanes run on the Claude plan, and the PR lane parks."

    assert len(_CI_EVAL_LANE.findall(planted)) == 2
    assert _WORKFLOW_RUNS_AN_EVAL.search("      - run: uv run t3 eval run --preset baseline")


def test_a_dream_pass_is_said_to_mint_no_ticket_and_the_batch_paragraph_is_written_once() -> None:
    code_skill = (REPO / "skills/code/SKILL.md").read_text(encoding="utf-8")

    assert lines_matching(_A_PASS_MINTS_A_TICKET, _rule_files()) == []
    assert _A_PASS_MINTS_A_TICKET.search("A pass with 300 pending gaps mints ONE such ticket, not 300.")
    assert code_skill.count("extra['dream_gap_batch']") == 1
    assert "mints no ticket" in code_skill


def test_a_rule_change_is_decided_by_a_person_before_it_is_admitted() -> None:
    skill = (REPO / "skills/directive/SKILL.md").read_text(encoding="utf-8")
    states = list(Directive.State.values)

    assert "Only the owner decides" in skill
    assert states.index(Directive.State.RATIFY_PENDING) < states.index(Directive.State.ADMITTED)


def test_the_deploy_runbook_tells_an_instance_to_allow_its_package_indexes() -> None:
    section = (REPO / "docs/deploy.md").read_text(encoding="utf-8").partition("\n### Package indexes\n")[2]
    section = section.partition("\n## ")[0]
    image_list = (REPO / EGRESS_ALLOWLIST).read_text(encoding="utf-8").splitlines()

    assert "`egress-allowlist`" in section
    assert [host for host in _PACKAGE_INDEX_HOSTS if f"`{host}`" not in section] == []
    assert {line.strip() for line in image_list}.isdisjoint(_PACKAGE_INDEX_HOSTS)
