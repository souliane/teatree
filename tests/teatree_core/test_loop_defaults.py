import tomllib
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.models import Loop
from teatree.loops.seed import seed_default_loops_and_prompts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULTS = _REPO_ROOT / "src/teatree/config/defaults.toml"
_PRESETS = ("present", "afk", "maintenance", "token-outage")
#: One (present, afk, maintenance, token-outage) row per loop. Maintenance runs followup and review, so it can
#: review and merge our own merge requests.
_SHIPPED_POSTURE: dict[str, tuple[bool, bool, bool, bool]] = {
    "arch_review": (True, True, False, False),
    "backlog_sweep": (True, True, False, False),
    "db_backup": (True, True, True, True),
    "directive_loop": (True, True, True, False),
    "dispatch": (True, True, True, False),
    "docs_refresh": (True, True, False, False),
    "dogfood": (True, True, True, False),
    "dream": (True, True, True, False),
    "followup": (True, True, True, False),
    "housekeeping": (True, True, True, True),
    "inbox": (True, True, True, False),
    "issue_implementer": (True, True, False, False),
    "news": (True, True, False, False),
    "resource_pressure": (True, True, True, True),
    "review": (True, True, True, False),
    "ship": (True, True, True, False),
    "snapshot_warmer": (True, True, True, True),
    "tickets": (True, True, False, False),
}
_CADENCES = {
    "tickets": (300, 3600),
    "ship": (300, 900),
    "review": (300, 900),
    "dispatch": (300, 900),
}


def test_only_slack_and_disabled_registry_floor_loops_tick_below_five_minutes() -> None:
    loops = tomllib.loads(_DEFAULTS.read_text(encoding="utf-8"))["loops"]
    exceptions = {"inbox", "resource_pressure"}
    assert {name: row["delay_seconds"] for name, row in loops.items() if row["delay_seconds"] < 300} == dict.fromkeys(
        exceptions, 60
    )


@pytest.mark.parametrize("name", _CADENCES)
def test_changed_cadences_replace_the_previous_shipped_values(name: str) -> None:
    row = tomllib.loads(_DEFAULTS.read_text(encoding="utf-8"))["loops"][name]
    old, new = _CADENCES[name]
    assert row["delay_seconds"] == new
    assert row["replaces_delay_seconds"] == old
    assert row["replaces_description"] != row["description"]


@pytest.mark.parametrize("loop", _SHIPPED_POSTURE)
def test_the_shipped_loop_preset_table_holds_the_owners_answer(loop: str) -> None:
    row = tomllib.loads(_DEFAULTS.read_text(encoding="utf-8"))["loop_presets"][loop]
    assert tuple(row[preset] for preset in _PRESETS) == _SHIPPED_POSTURE[loop]


def test_afk_masks_no_loop_that_present_runs() -> None:
    matrix = tomllib.loads(_DEFAULTS.read_text(encoding="utf-8"))["loop_presets"]
    assert {loop for loop, row in matrix.items() if row["present"] and not row["afk"]} == set()


class TestCadenceSeedUpgrade(TestCase):
    def test_seed_upgrades_old_defaults_and_preserves_operator_values(self) -> None:
        rows = tomllib.loads(_DEFAULTS.read_text(encoding="utf-8"))["loops"]
        seed_default_loops_and_prompts()
        for name, (old, new) in _CADENCES.items():
            with self.subTest(loop=name):
                Loop.objects.filter(name=name).update(delay_seconds=old, description=rows[name]["replaces_description"])
                seed_default_loops_and_prompts()
                loop = Loop.objects.get(name=name)
                assert (loop.delay_seconds, loop.description) == (new, rows[name]["description"])

                Loop.objects.filter(name=name).update(delay_seconds=old, description="operator description")
                seed_default_loops_and_prompts()
                loop.refresh_from_db()
                assert (loop.delay_seconds, loop.description) == (new, "operator description")

                Loop.objects.filter(name=name).update(delay_seconds=old + 1, description="operator description")
                seed_default_loops_and_prompts()
                loop.refresh_from_db()
                assert (loop.delay_seconds, loop.description) == (old + 1, "operator description")
