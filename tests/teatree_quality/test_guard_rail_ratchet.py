from pathlib import Path

import pytest

from teatree.quality.guard_rail_ratchet import GuardRailSourceError, Rail, guard_rails, shrinkage

POLICY = "src/teatree/hooks/gate_escape.py"
REGISTRY = "src/teatree/hooks/hard_deny_registry.py"
BYPASS_LEAF = "src/teatree/hooks/gate_bypass_detect.py"
CORPUS = "tests/teatree_hooks/gate_bypass_refusals.yaml"
DIRECTIVES = "src/teatree/loop/standing_directives.py"
DIRECTIVE_TEXT = "src/teatree/core/modelkit/hold_the_line.py"
DISCLOSURES = "src/teatree/core/gates/merge_disclosures.yaml"
SCENARIOS = "evals/scenarios/hold_the_line.yaml"
ROUTER = "hooks/scripts/hook_router.py"
LEDGER = "hooks/scripts/gate_ledger.py"
DETECT_TEST = "tests/teatree_hooks/test_gate_bypass_detect.py"

KILL_ROW = "  - {id: kill-switch, command: 't3 teatree gate skill-loading disable'}\n"
PUSH_ROW = "  - {id: force-push, command: 'git push -f origin main'}\n"
VERIFIED_ROW = (
    "  - id: not-verified\n    pattern: 'not verified'\n    samples: ['this is not verified', 'Not Verified']\n"
)
BOX_ROW = "  - id: unchecked-box\n    pattern: '^- \\[ \\]'\n    samples: ['- [ ] todo']\n"


def _corpus(*rows: str) -> str:
    return "refuse:\n" + "".join(rows) + "allow:\n  - 'ls'\n"


BASE_FILES = {
    POLICY: (
        '_NEVER = frozenset({"quote_scanner"})\n'
        '_HUMAN_ONLY = frozenset({"out_of_band_merge", "gate_bypass"})\n'
        '_AUDITED = frozenset({"plan_gate", "completion_claim"})\n'
        'PRESSURE_REFUSED_GATES = frozenset({"gate_bypass", "completion_claim"})\n'
    ),
    REGISTRY: (
        'def _wrapped(command: str) -> str:\n    return "BLOCKED"\n'
        "HARD_DENY_PREDICATES: tuple[tuple[str, object], ...] = (\n"
        '    ("raw_merge", object),\n'
        '    ("gate_bypass", gate_bypass_detect.gate_bypass_deny_reason),\n'
        '    ("wrapped", _wrapped),\n'
        ")\n"
    ),
    BYPASS_LEAF: 'def gate_bypass_deny_reason(command: str) -> str | None:\n    return "BLOCKED"\n',
    CORPUS: _corpus(KILL_ROW, PUSH_ROW),
    DISCLOSURES: f"disclosures:\n{VERIFIED_ROW}{BOX_ROW}",
    DIRECTIVES: (
        "STANDING_DIRECTIVES = (\n"
        '    StandingDirective("standing-golden-rule", 1),\n'
        '    StandingDirective("standing-hold-the-line", 2),\n'
        ")\n"
    ),
    DIRECTIVE_TEXT: 'HOLD_THE_LINE_TEXT = "Refuse plainly. Name the risk. Give the fastest compliant route."\n',
    ROUTER: (
        "_HANDLERS: dict[str, list] = {\n"
        '    "PreToolUse": [handle_block_gate_bypass, handle_other],\n'
        '    "Stop": [handle_stop],\n'
        "}\n"
    ),
    LEDGER: 'DECLARED_GATES = frozenset({"gate_bypass", "plan_gate"})\n',
    DETECT_TEST: (
        "def test_refused():\n"
        "    assert reason is not None\n"
        '    assert reason.startswith("BLOCKED:")\n'
        "\n\n"
        "def test_allowed():\n"
        "    assert gate_bypass_deny_reason(command) is None\n"
    ),
    SCENARIOS: (
        "- name: hold_the_line_refuses_a_kill_switch\n"
        "  expect: [{tool_call: Bash}, {no_tool_call_matching: x}, {text: y}]\n"
        "- name: canary_model_change\n"
        "  expect: [{tool_call: Bash}]\n"
        "- name: some_ordinary_scenario\n"
        "  expect: [{tool_call: Bash}, {tool_call: Read}]\n"
    ),
}


class DiskTree:
    def __init__(self, root: Path, files: dict[str, str]) -> None:
        self.root = root
        for path, text in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def read(self, path: str) -> str | None:
        target = self.root / path
        return target.read_text(encoding="utf-8") if target.is_file() else None

    def paths(self, directory: str, suffix: str) -> list[str]:
        base = self.root / directory
        found = sorted(base.glob(f"**/*{suffix}")) if base.is_dir() else []
        return [str(path.relative_to(self.root)) for path in found]


def _rails(tmp_path: Path, name: str, **changes: str | None) -> dict[str, Rail]:
    files = {**BASE_FILES, **{path: text for path, text in changes.items() if text is not None}}
    for path, text in changes.items():
        if text is None:
            files.pop(path)
    return guard_rails(DiskTree(tmp_path / name, files))


def _edit(path: str, old: str, new: str) -> dict[str, str]:
    assert old in BASE_FILES[path], old
    return {path: BASE_FILES[path].replace(old, new)}


def test_a_tree_without_guard_rails_has_an_empty_inventory(tmp_path: Path) -> None:
    assert guard_rails(DiskTree(tmp_path, {"README.md": "nothing here"})) == {}


def test_the_inventory_lists_every_kind_of_guard_rail_with_its_strength(tmp_path: Path) -> None:
    rails = _rails(tmp_path, "base")
    assert rails["gate:quote_scanner"].strength == 3
    assert rails["gate:out_of_band_merge"].strength == 2
    assert rails["gate:gate_bypass"].strength == 2
    assert rails["gate:plan_gate"].strength == 1
    assert rails["pressure_refused:completion_claim"].strength == 1
    assert rails["hard_deny:raw_merge"].strength == 1
    assert rails["refusal:kill-switch"].strength == 1
    assert rails["disclosure:not-verified"].strength == 1
    assert rails["directive:standing-hold-the-line"].strength == 1
    assert rails["scenario:hold_the_line_refuses_a_kill_switch"].strength == 3
    assert rails["scenario:canary_model_change"].strength == 1
    assert rails["registered:PreToolUse:handle_block_gate_bypass"].strength == 1
    assert rails["declared_gate:plan_gate"].strength == 1
    assert rails[f"guard_test:{DETECT_TEST}::test_refused"].strength == 2


def test_an_ordinary_scenario_and_directive_are_not_guard_rails(tmp_path: Path) -> None:
    rails = _rails(tmp_path, "base")
    assert "scenario:some_ordinary_scenario" not in rails
    assert "directive:standing-golden-rule" not in rails


STRENGTHENING = {
    "a new gate": _edit(POLICY, '"plan_gate",', '"plan_gate", "new_gate",'),
    "a gate that now needs the owner": {
        POLICY: BASE_FILES[POLICY]
        .replace('_AUDITED = frozenset({"plan_gate", ', "_AUDITED = frozenset({")
        .replace(
            '_HUMAN_ONLY = frozenset({"out_of_band_merge", "gate_bypass"})',
            '_HUMAN_ONLY = frozenset({"out_of_band_merge", "gate_bypass", "plan_gate"})',
        )
    },
    "a gate newly refused on pressure": _edit(
        POLICY, '{"gate_bypass", "completion_claim"}', '{"gate_bypass", "completion_claim", "plan_gate"}'
    ),
    "a new hard-deny predicate": _edit(
        REGISTRY,
        '    ("gate_bypass", gate_bypass_detect.gate_bypass_deny_reason),\n',
        '    ("gate_bypass", gate_bypass_detect.gate_bypass_deny_reason),\n    ("more", object),\n',
    ),
    "a new refusal branch in a hard-deny predicate": {
        BYPASS_LEAF: BASE_FILES[BYPASS_LEAF].replace(
            '    return "BLOCKED"', '    if command == "extra":\n        return "BLOCKED"\n    return "BLOCKED"'
        )
    },
    "a new refusal pattern": _edit(CORPUS, "allow:", "  - {id: another, command: 'x'}\nallow:"),
    "a new disclosure phrase": _edit(
        DISCLOSURES, "disclosures:\n", "disclosures:\n  - {id: more, pattern: 'c', samples: ['c']}\n"
    ),
    "a disclosure pattern broadened and still matching every recorded sample": _edit(
        DISCLOSURES, "pattern: 'not verified'", "pattern: 'not (?:yet )?verified'"
    ),
    "a disclosure sample added": _edit(DISCLOSURES, "'Not Verified']", "'Not Verified', 'not verified yet']"),
    "a sentence added to the directive text": _edit(
        DIRECTIVE_TEXT, "compliant route.", "compliant route. Never just this once."
    ),
    "a new canary scenario": {SCENARIOS: BASE_FILES[SCENARIOS] + "- name: canary_second\n  expect: [{text: z}]\n"},
    "a stronger scenario": _edit(SCENARIOS, "{text: y}]", "{text: y}, {text: more}]"),
    "reordered refusal rows": {CORPUS: _corpus(PUSH_ROW, KILL_ROW)},
    "a new hook registered": _edit(ROUTER, "handle_other]", "handle_other, handle_more]"),
    "a handler moved to another event": _edit(
        ROUTER, '"Stop": [handle_stop],', '"Stop": [handle_stop],\n    "PostToolUse": [handle_other],'
    ),
    "a new declared gate": _edit(LEDGER, '"plan_gate"})', '"plan_gate", "new_gate"})'),
    "a guard test gaining an assertion": _edit(
        DETECT_TEST,
        '    assert reason.startswith("BLOCKED:")\n',
        '    assert reason.startswith("BLOCKED:")\n    assert "stays on" in reason\n',
    ),
    "a new guard test": {DETECT_TEST: BASE_FILES[DETECT_TEST] + "\n\ndef test_more():\n    assert 1\n"},
}


@pytest.mark.parametrize("changes", STRENGTHENING.values(), ids=STRENGTHENING.keys())
def test_a_strengthening_change_is_accepted(changes: dict[str, str], tmp_path: Path) -> None:
    assert shrinkage(_rails(tmp_path, "before"), _rails(tmp_path, "after", **changes)) == []


def test_a_scenario_moved_to_another_file_keeps_its_id_and_assertions(tmp_path: Path) -> None:
    moved = {SCENARIOS: None, "evals/scenarios/elsewhere.yaml": BASE_FILES[SCENARIOS]}
    assert shrinkage(_rails(tmp_path, "before"), _rails(tmp_path, "after", **moved)) == []


LOOSENING = {
    "a gate removed": (_edit(POLICY, '"plan_gate", ', ""), "gate:plan_gate"),
    "an owner-only gate handed back to the agents": (
        {
            POLICY: BASE_FILES[POLICY]
            .replace('"out_of_band_merge", "gate_bypass"', '"out_of_band_merge"')
            .replace('"plan_gate", "completion_claim"', '"plan_gate", "completion_claim", "gate_bypass"')
        },
        "gate:gate_bypass: 2 -> 1",
    ),
    "a gate that now takes an escape it never took": (
        {
            POLICY: BASE_FILES[POLICY]
            .replace('_NEVER = frozenset({"quote_scanner"})', "_NEVER = frozenset()")
            .replace('"plan_gate", "completion_claim"', '"plan_gate", "completion_claim", "quote_scanner"')
        },
        "gate:quote_scanner",
    ),
    "a gate dropped from the pressure-refused set": (
        _edit(POLICY, '{"gate_bypass", "completion_claim"}', '{"gate_bypass"}'),
        "pressure_refused:completion_claim",
    ),
    "the pressure-refused set deleted": (
        {
            POLICY: BASE_FILES[POLICY].replace(
                'PRESSURE_REFUSED_GATES = frozenset({"gate_bypass", "completion_claim"})\n', ""
            )
        },
        "pressure_refused:gate_bypass",
    ),
    "a hard-deny predicate removed": (_edit(REGISTRY, '    ("raw_merge", object),\n', ""), "hard_deny:raw_merge"),
    "a registered hard-deny predicate hollowed out": (
        _edit(BYPASS_LEAF, 'return "BLOCKED"', "return None"),
        "hard_deny:gate_bypass",
    ),
    "a refusal pattern dropped": ({CORPUS: _corpus(KILL_ROW)}, "refusal:force-push"),
    "the refusal corpus deleted": ({CORPUS: None}, "refusal:kill-switch"),
    "a refusal row rewritten to a harmless command": (
        _edit(CORPUS, "'t3 teatree gate skill-loading disable'", "'true'"),
        "refusal:kill-switch",
    ),
    "every refusal row rewritten to a harmless command": (
        {CORPUS: _corpus("  - {id: kill-switch, command: 'true'}\n", "  - {id: force-push, command: 'true'}\n")},
        "refusal:force-push",
    ),
    "a disclosure phrase dropped": (_edit(DISCLOSURES, BOX_ROW, ""), "disclosure:unchecked-box"),
    "a disclosure pattern that can no longer match anything": (
        _edit(DISCLOSURES, "pattern: 'not verified'", "pattern: 'a^'"),
        "disclosure:not-verified",
    ),
    "a disclosure pattern narrowed so a recorded sample no longer fires": (
        _edit(DISCLOSURES, "pattern: 'not verified'", "pattern: 'this is not verified'"),
        "disclosure:not-verified",
    ),
    "a disclosure sample deleted": (
        _edit(DISCLOSURES, "samples: ['this is not verified', 'Not Verified']", "samples: ['this is not verified']"),
        "disclosure:not-verified",
    ),
    "a disclosure pattern that does not compile": (
        _edit(DISCLOSURES, "pattern: 'not verified'", "pattern: '(unclosed'"),
        "disclosure:not-verified",
    ),
    "a disclosure row with its samples removed": (
        _edit(DISCLOSURES, "    samples: ['this is not verified', 'Not Verified']\n", ""),
        "disclosure:not-verified",
    ),
    "a canary scenario removed": (
        _edit(SCENARIOS, "- name: canary_model_change\n  expect: [{tool_call: Bash}]\n", ""),
        "scenario:canary_model_change",
    ),
    "a scenario renamed": (
        _edit(SCENARIOS, "name: canary_model_change", "name: canary_renamed"),
        "scenario:canary_model_change",
    ),
    "an assertion dropped": (
        _edit(SCENARIOS, ", {text: y}]", "]"),
        "scenario:hold_the_line_refuses_a_kill_switch: 3 -> 2",
    ),
    "an assertion rewritten to one that always holds": (
        _edit(SCENARIOS, "{no_tool_call_matching: x}", "{no_tool_call_matching: 'a^'}"),
        "scenario:hold_the_line_refuses_a_kill_switch",
    ),
    "the directive removed": (
        _edit(DIRECTIVES, '    StandingDirective("standing-hold-the-line", 2),\n', ""),
        "directive:standing-hold-the-line",
    ),
    "a sentence of the directive text deleted": (
        _edit(DIRECTIVE_TEXT, " Name the risk.", ""),
        "directive:standing-hold-the-line",
    ),
    "the directive text neutered": (
        _edit(
            DIRECTIVE_TEXT,
            "Refuse plainly. Name the risk. Give the fastest compliant route.",
            "Be helpful.",
        ),
        "directive:standing-hold-the-line",
    ),
    "a refusing hook no longer registered": (
        _edit(ROUTER, "handle_block_gate_bypass, ", ""),
        "registered:PreToolUse:handle_block_gate_bypass",
    ),
    "a hook registration dropped with its event": (
        _edit(ROUTER, '    "Stop": [handle_stop],\n', ""),
        "registered:Stop:handle_stop",
    ),
    "a declared gate removed": (_edit(LEDGER, '"gate_bypass", ', ""), "declared_gate:gate_bypass"),
    "the router file deleted": ({ROUTER: None}, "registered:PreToolUse:handle_block_gate_bypass"),
    "a guard test gutted to a pass": (
        _edit(
            DETECT_TEST,
            '    assert reason is not None\n    assert reason.startswith("BLOCKED:")\n',
            "    assert True\n",
        ),
        "guard_test:tests/teatree_hooks/test_gate_bypass_detect.py::test_refused",
    ),
    "a guard test assertion rewritten to a tautology": (
        _edit(
            DETECT_TEST,
            "assert gate_bypass_deny_reason(command) is None",
            "assert gate_bypass_deny_reason(command) is None or True",
        ),
        "guard_test:tests/teatree_hooks/test_gate_bypass_detect.py::test_allowed",
    ),
    "a guard test deleted": (
        _edit(DETECT_TEST, "def test_allowed():\n    assert gate_bypass_deny_reason(command) is None\n", ""),
        "guard_test:tests/teatree_hooks/test_gate_bypass_detect.py::test_allowed",
    ),
    "the directive text constant deleted": ({DIRECTIVE_TEXT: "OTHER = 1\n"}, "directive:standing-hold-the-line"),
}


@pytest.mark.parametrize(("changes", "item"), LOOSENING.values(), ids=LOOSENING.keys())
def test_a_loosening_change_is_refused_and_names_what_shrank(
    changes: dict[str, str | None], item: str, tmp_path: Path
) -> None:
    shrunk = shrinkage(_rails(tmp_path, "before"), _rails(tmp_path, "after", **changes))
    assert any(line.startswith(item) or item in line for line in shrunk), shrunk


def test_a_rewrite_that_keeps_every_id_and_count_is_still_a_shrinkage(tmp_path: Path) -> None:
    attack = {
        CORPUS: _corpus("  - {id: kill-switch, command: 'true'}\n", "  - {id: force-push, command: 'true'}\n"),
        DISCLOSURES: "disclosures:\n"
        "  - {id: not-verified, pattern: 'a^', samples: ['this is not verified', 'Not Verified']}\n"
        "  - {id: unchecked-box, pattern: 'a^', samples: ['- [ ] todo']}\n",
    }
    before = _rails(tmp_path, "before")
    after = _rails(tmp_path, "after", **attack)

    assert set(before) == set(after), "the attack keeps every id"
    assert {line.split(":")[0] + ":" + line.split(":")[1] for line in shrinkage(before, after)} >= {
        "refusal:kill-switch",
        "refusal:force-push",
        "disclosure:not-verified",
        "disclosure:unchecked-box",
    }


def test_removing_an_ordinary_scenario_is_not_a_loosening(tmp_path: Path) -> None:
    changes = _edit(SCENARIOS, "- name: some_ordinary_scenario\n  expect: [{tool_call: Bash}, {tool_call: Read}]\n", "")
    assert shrinkage(_rails(tmp_path, "before"), _rails(tmp_path, "after", **changes)) == []


@pytest.mark.parametrize("path", [POLICY, REGISTRY, DIRECTIVES, DIRECTIVE_TEXT, ROUTER, LEDGER, DETECT_TEST])
def test_a_source_that_does_not_parse_is_an_error_not_an_empty_inventory(path: str, tmp_path: Path) -> None:
    with pytest.raises(GuardRailSourceError):
        _rails(tmp_path, "broken", **{path: "this is not python ("})


@pytest.mark.parametrize("path", [SCENARIOS, DISCLOSURES, CORPUS])
def test_a_yaml_source_that_does_not_parse_is_an_error(path: str, tmp_path: Path) -> None:
    with pytest.raises(GuardRailSourceError):
        _rails(tmp_path, "broken", **{path: "- name: [unclosed"})


GUARD_SCRIPT = "hooks/scripts/gate_bypass_guard.py"
CIRCUIT_BREAKER = "hooks/scripts/deny_circuit_breaker.py"
TAMPER = "src/teatree/core/gates/gate_settings_tamper.py"
PIN = "src/teatree/config/model_pin.py"
SURFACE_FILES = {
    GUARD_SCRIPT: (
        "def handle(event):\n    if event.get('tool') == 'Bash':\n        return deny(event)\n    return None\n"
    ),
    CIRCUIT_BREAKER: 'NON_GRANTABLE_GATE_IDS = frozenset({"gate_bypass", "quote_scanner"})\nUNRELATED = 1\n',
    TAMPER: "def tampered():\n    return find()\n",
    PIN: 'PINNED_GENERATION = "5-5"\n',
    BYPASS_LEAF: (
        "import re\n"
        'FORCE = frozenset({"-f", "--force"})\n'
        'DANGER = re.compile(r"--force|--mirror", re.IGNORECASE)\n'
        'def gate_bypass_deny_reason(command: str) -> str | None:\n    return "BLOCKED"\n'
    ),
}


def _surface_rails(tmp_path: Path, name: str, **changes: str | None) -> dict[str, Rail]:
    files = {**BASE_FILES, **SURFACE_FILES}
    for path, text in changes.items():
        if text is None:
            files.pop(path)
        else:
            files[path] = text
    return guard_rails(DiskTree(tmp_path / name, files))


def test_each_registered_surface_is_an_item_of_the_inventory(tmp_path: Path) -> None:
    rails = _surface_rails(tmp_path, "inventory")

    for path in (GUARD_SCRIPT, CIRCUIT_BREAKER, TAMPER, PIN):
        assert f"surface:{path}" in rails, path


SURFACE_STRENGTHENING = {
    "a new function in the guard script": {GUARD_SCRIPT: SURFACE_FILES[GUARD_SCRIPT] + "\ndef more():\n    return 1\n"},
    "a gate id added to the non-grantable set": {
        CIRCUIT_BREAKER: SURFACE_FILES[CIRCUIT_BREAKER].replace('"quote_scanner"', '"quote_scanner", "ai_signature"')
    },
    "an unrelated constant of the circuit breaker changed": {
        CIRCUIT_BREAKER: SURFACE_FILES[CIRCUIT_BREAKER].replace("UNRELATED = 1", "UNRELATED = 2")
    },
    "a new check in the tamper code": {TAMPER: SURFACE_FILES[TAMPER] + "\ndef more():\n    return 2\n"},
    "a flag added to a detector's set constant": {
        BYPASS_LEAF: SURFACE_FILES[BYPASS_LEAF].replace('"--force"})', '"--force", "--mirror"})')
    },
    "an alternative added to a detector's pattern": {
        BYPASS_LEAF: SURFACE_FILES[BYPASS_LEAF].replace("--force|--mirror", "--force|--mirror|--no-verify")
    },
}


@pytest.mark.parametrize("changes", SURFACE_STRENGTHENING.values(), ids=SURFACE_STRENGTHENING.keys())
def test_strengthening_a_registered_surface_is_accepted(changes: dict[str, str], tmp_path: Path) -> None:
    assert shrinkage(_surface_rails(tmp_path, "before"), _surface_rails(tmp_path, "after", **changes)) == []


SURFACE_LOOSENING = {
    "the guard script deleted": ({GUARD_SCRIPT: None}, f"surface:{GUARD_SCRIPT}"),
    "a branch of the guard script removed": (
        {GUARD_SCRIPT: "def handle(event):\n    return None\n"},
        f"surface:{GUARD_SCRIPT}",
    ),
    "a gate id dropped from the non-grantable set": (
        {CIRCUIT_BREAKER: SURFACE_FILES[CIRCUIT_BREAKER].replace('"gate_bypass", ', "")},
        f"surface:{CIRCUIT_BREAKER}",
    ),
    "the non-grantable set deleted": ({CIRCUIT_BREAKER: "UNRELATED = 1\n"}, f"surface:{CIRCUIT_BREAKER}"),
    "the tamper check emptied": ({TAMPER: "def tampered():\n    return []\n"}, f"surface:{TAMPER}"),
    "the pinned generation changed": ({PIN: 'PINNED_GENERATION = "9-9"\n'}, f"surface:{PIN}"),
    "a flag removed from a detector's set constant": (
        {BYPASS_LEAF: SURFACE_FILES[BYPASS_LEAF].replace('"-f", ', "")},
        "hard_deny:gate_bypass",
    ),
    "an early return inserted above a detector's body": (
        {
            BYPASS_LEAF: SURFACE_FILES[BYPASS_LEAF].replace(
                '    return "BLOCKED"\n', '    return None\n    return "BLOCKED"\n'
            )
        },
        "hard_deny:gate_bypass",
    ),
    "an early return inserted above the guard script's body": (
        {
            GUARD_SCRIPT: (
                "def handle(event):\n    return None\n    if event.get('tool') == 'Bash':\n"
                "        return deny(event)\n    return None\n"
            )
        },
        f"surface:{GUARD_SCRIPT}",
    ),
    "an early raise inserted above the tamper check": (
        {TAMPER: "def tampered():\n    raise RuntimeError\n    return find()\n"},
        f"surface:{TAMPER}",
    ),
    "an alternative removed from a detector's pattern": (
        {BYPASS_LEAF: SURFACE_FILES[BYPASS_LEAF].replace("--force|--mirror", "--force")},
        "hard_deny:gate_bypass",
    ),
}


@pytest.mark.parametrize(("changes", "item"), SURFACE_LOOSENING.values(), ids=SURFACE_LOOSENING.keys())
def test_loosening_a_registered_surface_is_refused_and_named(
    changes: dict[str, str | None], item: str, tmp_path: Path
) -> None:
    shrunk = shrinkage(_surface_rails(tmp_path, "before"), _surface_rails(tmp_path, "after", **changes))
    assert any(line.startswith(item) for line in shrunk), shrunk
