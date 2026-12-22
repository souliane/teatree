"""Tests for ``scripts/hooks/check_no_instance_leak.py`` — the opaque-ID overlay gate.

Drives the real ``main(argv)`` in-process against tmp_path overlay trees (no mocks;
the script reuses teatree's ``opaque_id`` matcher and the test exercises it end to
end), plus one subprocess smoke test for the entry-point wiring.
"""

import subprocess
import sys
from pathlib import Path

import check_no_instance_leak
import pytest

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "hooks" / "check_no_instance_leak.py"


def _overlay_tree(root: Path) -> Path:
    overlay = root / "src" / "teatree" / "ops"
    overlay.mkdir(parents=True)
    return overlay


def test_real_opaque_id_trips_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "settings.py").write_text('CHANNEL = "D0ZM4XN8BCV"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 1
    out = capsys.readouterr().out
    assert "D0ZM4XN8BCV" in out
    assert "src/teatree/ops/settings.py" in out


def test_clean_tree_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "settings.py").write_text('CHANNEL_NAME = "review-team"\nVALUE = 42\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_leak_scan_allow_marker_exempts_a_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay_tree(tmp_path)
    # An invented keyboard-row id: the marker, not the id, is what this test exercises.
    (overlay / "settings.py").write_text('CHANNEL = "C0PL5OK9IJU"  # leak-scan:allow\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0


def test_brand_vocabulary_is_not_gated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "settings.py").write_text('NAME = "example"\nREPO = "example-product"\nSLUG = "t3-teatree"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0


def test_only_scans_overlay_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _overlay_tree(tmp_path)
    elsewhere = tmp_path / "docs"
    elsewhere.mkdir()
    (elsewhere / "notes.md").write_text("channel D0ZM4XN8BCV\n")
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0


def test_explicit_file_arg_outside_roots_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _overlay_tree(tmp_path)
    stray = tmp_path / "docs" / "n.md"
    stray.parent.mkdir()
    stray.write_text('id = "D0ZM4XN8BCV"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main(["docs/n.md"]) == 0


def test_explicit_file_arg_inside_roots_is_scanned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "s.py").write_text('id = "D0ZM4XN8BCV"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main(["src/teatree/ops/s.py"]) == 1


def test_unreadable_file_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "blob.py").write_bytes(b"\xff\xfe garbage \x00")
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0


@pytest.mark.parametrize("suffix", [".py", ".md", ".yaml", ".json", ".sh", ".ts", ".tsx", ".js", ".svg", ".patch"])
def test_scans_each_text_suffix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / f"file{suffix}").write_text('id = "D0ZM4XN8BCV"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 1


def test_every_tracked_suffix_under_the_scan_roots_is_scanned() -> None:
    """What the gate is POINTED at and what it READS must not drift apart."""
    repo_root = Path(__file__).resolve().parents[2]
    tracked = subprocess.run(
        ["git", "ls-files", *check_no_instance_leak.SCAN_ROOTS],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    suffixes = {Path(path).suffix for path in tracked if Path(path).suffix}

    assert suffixes <= set(check_no_instance_leak.TEXT_SUFFIXES)


def test_non_text_suffix_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "data.bin").write_text('id = "D0ZM4XN8BCV"\n')
    monkeypatch.chdir(tmp_path)

    assert check_no_instance_leak.main([]) == 0


def test_subprocess_entry_point(tmp_path: Path) -> None:
    overlay = _overlay_tree(tmp_path)
    (overlay / "settings.py").write_text('CHANNEL = "D0ZM4XN8BCV"\n')

    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True, check=False)

    assert result.returncode == 1
    assert "D0ZM4XN8BCV" in result.stdout


def _slack_user_ids(findings: list[tuple[Path, int, str, str]]) -> list[tuple[Path, int, str, str]]:
    return [finding for finding in findings if finding[2].startswith("U")]


def test_a_slack_user_id_planted_in_core_is_found(tmp_path: Path) -> None:
    planted = tmp_path / "src" / "teatree" / "core" / "notify_targets.py"
    planted.parent.mkdir(parents=True)
    planted.write_text('OWNER = "U0QW3ER7TYU"\n')

    assert [finding[2] for finding in _slack_user_ids(check_no_instance_leak._scan([planted]))] == ["U0QW3ER7TYU"]


def test_no_slack_user_id_literal_anywhere_in_src() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    tracked = subprocess.run(
        ["git", "ls-files", "src"], cwd=repo_root, capture_output=True, text=True, check=True
    ).stdout.split()

    assert _slack_user_ids(check_no_instance_leak._scan([repo_root / path for path in tracked])) == []
