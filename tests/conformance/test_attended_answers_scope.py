import inspect
from pathlib import Path

import pytest

from teatree.cli import app, register_overlay_commands
from teatree.cli_reference import command_paths
from teatree.core.management.commands.questions import Command
from teatree.skill_support import loading
from teatree.skill_support.index import build_skill_index
from teatree.skill_support.loading import _PHASE_TO_SKILL, SkillLoadingPolicy
from tests._doc_corpus import blueprint_corpus
from tests.quality._anchor_prose import covered_bytes, load_ledger, window_digests

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills/interactive/references/factory-host-session.md"
COORDINATING = ROOT / "skills/coordinating/SKILL.md"
_OWNER_LIMITS = [
    "spending money",
    "irreversible deletion of work that exists on no remote",
    "widening a security posture or a credential's use",
    "anything said to a colleague in the owner's name",
]
_RECORDED_RULE_RISKS = [
    "a sub-agent of this session cannot be told apart from the session itself",
    "a scheduled tick inside this session cannot be told apart from a live human turn",
]


def _answer_policy() -> str:
    section = COORDINATING.read_text(encoding="utf-8").split("## Resolve settled owner cards and agent asks", 1)[1]
    return section.split("\n## ", 1)[0]


def test_attended_answer_scope_names_headless_mailbox_and_owner_limit() -> None:
    policy = _answer_policy()
    assert "A headless coordinator may answer its own agents' architecture questions" in policy
    assert "scope and architecture questions" not in policy
    assert "it does not dismiss live owner cards" in policy


def test_blueprint_and_skill_agree_the_headless_coordinator_answers_only_from_a_matched_decision() -> None:
    blueprint = blueprint_corpus(ROOT)
    for phrase in (
        "A headless coordinator may answer its agents' settled architecture questions through the direct mailbox",
        "it never dismisses a live owner card",
        "Before display, the control plane resolves a pending architecture card only from an owner-channel answer",
        "Money, irreversible deletion of unpushed work, widening credentials or security, and words in the owner's",
    ):
        assert phrase in blueprint
    assert "Before a new architecture card is mirrored, the control plane reuses an exact owner-channel answer" in (
        _answer_policy()
    )
    for text in (blueprint, COORDINATING.read_text(encoding="utf-8")):
        assert "headless orchestrator" not in text
        assert "deterministic coordinator" not in text


def test_layer_rule_is_once_in_rules_and_standing_answers_cover_recurring_cases() -> None:
    stub = (ROOT / "skills/rules/SKILL.md").read_text(encoding="utf-8")
    reference = (ROOT / "skills/rules/references/asking-questions.md").read_text(encoding="utf-8")
    assert stub.count("Decide from the standing answers, the recorded owner grants") == 1
    assert "headless agent asks its orchestrator through the direct mailbox" in stub
    for case in (
        "Working folder",
        "Held pull request",
        "Round ceiling",
        "Repair halt",
        "Stuck ticket",
        "Unrecordable review",
        "News batch",
        "Agent-asked implementation details",
    ):
        assert reference.count(f"**{case}:**") == 1


def test_attended_answer_uses_interactive_resolver() -> None:
    assert "questions dismiss <id> --resolver agent:interactive" in SKILL.read_text(encoding="utf-8")


def _assert_prose_peg(anchor: str, path: str, *, expected_paths: set[str] | None = None) -> list[str]:
    ledger = load_ledger(anchor)
    assert set(ledger.pegs) == (expected_paths or {path})
    prose = (ROOT / path).read_text(encoding="utf-8")
    actual = window_digests(prose, anchor, ledger.radius)
    assert actual
    assert [sha for sha, _window in actual] == list(ledger.pegs[path])
    assert covered_bytes(prose, anchor, ledger.radius) == ledger.coverage[path]
    return [window for _sha, window in actual]


@pytest.mark.parametrize(
    ("anchor", "pegged"),
    [
        ("This hold requires the owner's per-PR authorization", {"docs/BLUEPRINT.md"}),
        ("A headless coordinator may answer", {"docs/BLUEPRINT.md", "skills/coordinating/SKILL.md"}),
    ],
)
def test_blueprint_owner_rule_clauses_are_pegged(anchor: str, pegged: set[str]) -> None:
    _assert_prose_peg(anchor, "docs/BLUEPRINT.md", expected_paths=pegged)


def test_checkout_policy_names_factory_retry_without_an_owner_card() -> None:
    workspace = (ROOT / "skills/workspace/SKILL.md").read_text(encoding="utf-8")
    assert "Unsafe checkout state stays parked for an internal retry" in workspace
    assert "A checkout refusal gets no owner card ([`factory-watch.md`]" in _answer_policy()
    factory_watch = (ROOT / "skills/coordinating/references/factory-watch.md").read_text(encoding="utf-8")
    assert "Do not create, answer, or dismiss an owner card for a checkout refusal" in factory_watch
    for skill in (SKILL, COORDINATING):
        assert "For a checkout card," not in skill.read_text(encoding="utf-8")
    assert "A refusal that cannot be attested asks the owner in Slack" not in workspace


def test_factory_checkout_route_is_pegged() -> None:
    _assert_prose_peg("Unsafe checkout state stays parked for an internal retry", "skills/workspace/SKILL.md")


def test_attended_checkout_teaches_custody_proven_factory_recovery() -> None:
    windows = _assert_prose_peg("Factory retries may re-attest interrupted writer files", "skills/interactive/SKILL.md")
    assert any("this does not attest hand edits" in window for window in windows)


@pytest.mark.parametrize("limit", _OWNER_LIMITS)
def test_attended_answer_policy_keeps_owner_limits(limit: str) -> None:
    text = COORDINATING.read_text(encoding="utf-8")
    assert "Resolve settled owner cards and agent asks" in text
    assert "below Rules 0-5" in text
    assert limit in text


@pytest.mark.parametrize(
    ("skill", "command"),
    [(COORDINATING, "questions list"), (SKILL, "questions dismiss"), (SKILL, "questions apply-recorded")],
)
def test_attended_answer_commands_exist(skill: Path, command: str) -> None:
    text = skill.read_text(encoding="utf-8")
    register_overlay_commands(allowlist={"t3-teatree"})
    assert f"t3 <overlay> {command}" in text
    assert f"t3 teatree {command}" in command_paths(app)


def test_headless_rules_do_not_answer_owner_cards() -> None:
    rendered = (ROOT / "skills" / "rules" / "RULES.md").read_text(encoding="utf-8")
    assert "0. **Nothing may endanger security or leak:**" in rendered
    for retired in ("Rule " + "-1", "Impersonate", "in the owner" + "'s place", "in his place"):
        assert retired not in rendered


def test_runtime_phases_do_not_load_the_attended_skill(tmp_path: Path) -> None:
    policy = SkillLoadingPolicy()
    for phase in _PHASE_TO_SKILL:
        bundle = policy.select_for_runtime_phase(cwd=tmp_path, phase=phase, overlay_skill_metadata={})
        assert bundle.lifecycle_skill
        assert bundle.skills
        assert "interactive" not in bundle.skills


def test_every_runtime_phase_loads_the_shared_layer_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loading, "harness_skills_dirs", lambda: [ROOT / "skills"])
    policy = SkillLoadingPolicy()
    index = build_skill_index([ROOT / "skills"])
    for phase in _PHASE_TO_SKILL:
        bundle = policy.select_for_runtime_phase(
            cwd=tmp_path, phase=phase, overlay_skill_metadata={}, skill_index=index
        )
        assert "rules" in bundle.skills, phase


def _recorded_rule_policy() -> str:
    section = SKILL.read_text(encoding="utf-8").split("- **Recorded owner rules:**", 1)[1]
    return section.split("\n- **", 1)[0].split("\n## ", 1)[0]


def test_attended_recorded_rule_command_sits_with_the_settled_card_commands() -> None:
    text = SKILL.read_text(encoding="utf-8")
    policy = _recorded_rule_policy()
    assert "t3 <overlay> questions apply-recorded <id> '<recorded option>'" in policy
    assert text.index("questions dismiss <id> --resolver agent:interactive") < text.index("questions apply-recorded")


@pytest.mark.parametrize("limit", _OWNER_LIMITS)
def test_attended_recorded_rule_names_the_limits_it_never_crosses(limit: str) -> None:
    assert limit in _recorded_rule_policy()


def test_attended_recorded_rule_never_answers_a_directive_ratification() -> None:
    assert "Ratifying a directive is never answered this way" in _recorded_rule_policy()


@pytest.mark.parametrize("risk", _RECORDED_RULE_RISKS)
def test_each_identity_gap_is_an_accepted_risk_in_the_skill_and_the_command(risk: str) -> None:
    assert risk in _recorded_rule_policy()
    assert risk in (inspect.getdoc(Command.apply_recorded) or "")
