# test-path: cross-cutting
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.ci import regenerate_docs
from scripts.hooks import generate_defaults_toml as gen
from scripts.hooks.generated_doc_staging import NO_STAGE_SETTING
from teatree.config.cold_defaults import DEFAULTS_TOML
from tests._ci_workflows import REPO_ROOT
from tests.teatree_quality.test_generated_docs_and_durations import _hooks

HOOK = "generate-defaults-toml"
SCRIPT = "scripts/hooks/generate_defaults_toml.py"


def _hook_command() -> tuple[str, ...]:
    return regenerate_docs.hook_command(_hooks()[HOOK])


def _ci_command() -> tuple[str, ...]:
    ran: list[tuple[str, ...]] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(REPO_ROOT)
        patch.setattr(
            regenerate_docs.subprocess,
            "run",
            lambda command, **_: ran.append(tuple(command)) or subprocess.CompletedProcess(command, 0),
        )
        assert regenerate_docs.main([]) == 0
    [command] = [command for command in ran if SCRIPT in command]
    return command


@pytest.fixture
def planted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    committed = DEFAULTS_TOML.read_text(encoding="utf-8")
    drifted = re.sub(
        r"^review_auto_daily_cap = 10 ", "review_auto_daily_cap = 99 ", committed, count=1, flags=re.MULTILINE
    )
    assert drifted != committed
    target = tmp_path / "defaults.toml"
    target.write_text(drifted, encoding="utf-8")
    monkeypatch.setattr(gen, "DEFAULTS_TOML", target)
    return target


def test_the_committed_file_is_already_what_the_declarations_render() -> None:
    assert gen.main([]) == 0


def test_drift_is_reported_and_left_in_place(planted: Path) -> None:
    before = planted.read_text(encoding="utf-8")

    assert gen.main([]) == 1
    assert planted.read_text(encoding="utf-8") == before


def test_a_hand_edit_of_the_file_runs_the_hook() -> None:
    assert re.search(_hooks()[HOOK]["files"], "src/teatree/config/defaults.toml")


@pytest.mark.parametrize("command", [_hook_command, _ci_command], ids=["prek hook", "ci regeneration"])
def test_the_configured_command_keeps_a_hand_edit_and_names_the_regeneration(
    planted: Path,
    command: Callable[[], tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    argv = command()
    assert "--write" not in argv
    monkeypatch.setenv(NO_STAGE_SETTING, "1")
    before = planted.read_text(encoding="utf-8")

    assert gen.main(list(argv[argv.index(SCRIPT) + 1 :])) == 1
    assert planted.read_text(encoding="utf-8") == before
    assert f"uv run python {SCRIPT} --write" in capsys.readouterr().out


def test_write_puts_the_declared_value_back(planted: Path) -> None:
    assert gen.main(["--write"]) == 0
    assert planted.read_text(encoding="utf-8") == DEFAULTS_TOML.read_text(encoding="utf-8")


def test_statusline_default_drift_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = gen.STATUSLINE_SH.read_text(encoding="utf-8")
    drifted = original.replace("_CADENCE_DEFAULT=720", "_CADENCE_DEFAULT=900", 1)
    assert drifted != original
    target = tmp_path / "statusline.sh"
    target.write_text(drifted, encoding="utf-8")
    monkeypatch.setattr(gen, "STATUSLINE_SH", target)

    assert gen.main([]) == 1
    assert target.read_text(encoding="utf-8") == drifted


def test_statusline_block_renders_the_loop_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gen, "LOOP_CADENCE_SECONDS", 900)

    block = gen.render_statusline_defaults(gen.STATUSLINE_SH.read_text(encoding="utf-8"))

    assert "# BEGIN GENERATED: statusline defaults\n_CADENCE_DEFAULT=900\n# END GENERATED" in block
