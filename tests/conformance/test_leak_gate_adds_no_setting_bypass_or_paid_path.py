"""The leak gates add no setting, no bypass and no paid path (rubric criterion 18).

Later changes to the leak gates extend the lists below; a gate module that grows a
switch, an override or a metered call turns one of these red.
"""

import re
from pathlib import Path

import pytest

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS

ROOT = Path(__file__).resolve().parents[2]
PUBLISH_GATE = ROOT / "hooks" / "scripts" / "secret_publish_gate.py"

#: Every gate module and script; each is read for the metered-credential names below.
GATE_FILES = (
    PUBLISH_GATE,
    ROOT / "scripts" / "privacy_scan.py",
    ROOT / "src" / "teatree" / "hooks" / "pushed_text.py",
    ROOT / "src" / "teatree" / "hooks" / "privacy_generic_detectors.py",
    ROOT / "src" / "teatree" / "core" / "gates" / "privacy_gate.py",
)

_LEAK_GATE_SETTING_WORDS = re.compile(
    r"leak|privacy|term_|scan|identity|placeholder|metered|clearance|bypass|skip|fail_open|review_gate"
)
#: The settings that already mention the leak gates, their money or their escapes. A leak-gate change adds none.
_EXISTING_LEAK_GATE_SETTINGS = frozenset(
    {
        "factory_commit_identity",
    }
)

_METERED_NAMES = (
    "resolve_api_key_credential",
    "AnthropicApiKeyCredential",
    "api_key_lane_available",
    "anthropic_api_key_pass_paths",
    "ANTHROPIC_API_KEY",
)


def _code_lines(path: Path) -> str:
    return "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
    )


def test_no_leak_gate_setting_is_added() -> None:
    mentioning_the_gates = {key for key in ALL_KNOWN_CONFIG_SETTINGS if _LEAK_GATE_SETTING_WORDS.search(key)}

    assert mentioning_the_gates == _EXISTING_LEAK_GATE_SETTINGS


@pytest.mark.parametrize("gate_file", GATE_FILES, ids=lambda path: path.name)
def test_no_gate_module_names_a_metered_credential(gate_file: Path) -> None:
    assert gate_file.is_file(), f"{gate_file} is listed as a gate module but does not exist"
    text = gate_file.read_text(encoding="utf-8")

    assert [name for name in _METERED_NAMES if name in text] == []


def test_the_publish_gate_reads_no_false_positive_grant_and_is_never_routed_through_the_fail_open_helper() -> None:
    code = _code_lines(PUBLISH_GATE)

    assert "fp-confirmed" not in code
    assert "_fail_open_or_deny" not in code
