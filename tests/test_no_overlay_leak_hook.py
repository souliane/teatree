"""Tests for the core opaque-id gate (``scripts/hooks/check_no_overlay_leak.py``).

A real-shaped channel/DM/user/app/team id (``C0…``/``D0…``/``U0…``/``A0…``/``T0…``) is an internal
reference with no dictionary word. A synthetic-placeholder allowlist keeps fixtures/examples
(``C0DEMO*``, ``U01ABCD1234`` …) from tripping.
"""

import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "hooks" / "check_no_overlay_leak.py"
_OPAQUE = "C0ZX91QWERT"


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _seed(root: Path, relpath: str, content: str) -> Path:
    target = root / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class TestNoOverlayLeakHook:
    def test_passes_on_clean_tree(self, tmp_path: Path) -> None:
        _seed(tmp_path, "src/teatree/foo.py", "def foo() -> None:\n    pass\n")
        _seed(tmp_path, "docs/README.md", "# TeaTree\n\nGeneric docs.\n")

        assert _run(tmp_path).returncode == 0

    def test_ignores_files_outside_scan_roots(self, tmp_path: Path) -> None:
        _seed(tmp_path, "overlays/x/README.md", f"channel {_OPAQUE}\n")

        assert _run(tmp_path).returncode == 0

    def test_ignores_non_text_suffixes(self, tmp_path: Path) -> None:
        _seed(tmp_path, "src/teatree/static/img.bin", f"{_OPAQUE} bytes here\n")

        assert _run(tmp_path).returncode == 0


class TestOpaqueIdDetection:
    def test_real_shaped_slack_id_is_caught(self, tmp_path: Path) -> None:
        _seed(tmp_path, "src/teatree/foo.py", f"CHANNEL = '{_OPAQUE}'\n")
        result = _run(tmp_path)
        assert result.returncode == 1, result.stdout
        assert _OPAQUE in result.stdout

    @pytest.mark.parametrize("placeholder", ["C0DEMOCHAN1", "U01ABCD1234", "D0CACHED", "U0AAAAAAAAA"])
    def test_synthetic_placeholder_id_is_not_caught(self, tmp_path: Path, placeholder: str) -> None:
        _seed(tmp_path, "src/teatree/foo.py", f"VALUE = '{placeholder}'\n")
        assert _run(tmp_path).returncode == 0

    @pytest.mark.parametrize(
        "relpath",
        [
            "skills/some-skill/SKILL.md",
            "agents/planner.md",
            "tests/test_thing.py",
            "scripts/do_thing.py",
            "README.md",
            "docs/BLUEPRINT.md",
            "AGENTS.md",
        ],
    )
    def test_opaque_id_caught_in_every_scanned_root(self, tmp_path: Path, relpath: str) -> None:
        _seed(tmp_path, relpath, f"channel {_OPAQUE}\n")
        result = _run(tmp_path)
        assert result.returncode == 1, result.stdout
        assert _OPAQUE in result.stdout
