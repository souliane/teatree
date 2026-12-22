"""The stand-in skill source the image smoke boots with loads without resolving a data directory."""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
STAND_IN = REPO_ROOT / "scripts" / "ci" / "deploy_init_skill_source.py"


def test_loading_the_stand_in_script_resolves_no_data_dir_before_it_sandboxes_one() -> None:
    """In a primary clone an early resolve lands on the box's control-DB volume, which CI does not have."""
    probe = (
        "import importlib.util\n"
        "import teatree.paths as paths\n"
        "calls = []\n"
        "for name in ('resolve_data_dir', 'data_dir_root'):\n"
        "    original = getattr(paths, name)\n"
        "    setattr(paths, name, lambda *a, _o=original, _n=name, **k: (calls.append(_n), _o(*a, **k))[1])\n"
        f"spec = importlib.util.spec_from_file_location('stand_in', {str(STAND_IN)!r})\n"
        "spec.loader.exec_module(importlib.util.module_from_spec(spec))\n"
        "print(calls)\n"
    )

    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)

    assert result.stdout.strip() == "[]"
