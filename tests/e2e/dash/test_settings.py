import os
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_READ_BACK = (
    "import e2e.dash.settings as s; "
    "print(s.DEBUG, s.MIDDLEWARE.index('e2e.dash.scratch_login.ScratchOperatorLoginMiddleware') "
    "< s.MIDDLEWARE.index('teatree.core.middleware.OperatorLoginRequiredMiddleware'))"
)


def test_the_lane_settings_load_beside_the_test_overlay_entry_point_with_debug_off(tmp_path: Path) -> None:
    path = os.pathsep.join(str(_REPO / part) for part in (".", "src", "tests"))
    env = {
        **os.environ,
        "PYTHONPATH": path,
        "XDG_DATA_HOME": str(tmp_path),
        "FACTORY_DEBUG": "0",
        "FACTORY_SECRET_KEY": "",
        "HOME": str(tmp_path),
    }

    result = subprocess.run(
        [sys.executable, "-c", _READ_BACK], cwd=_REPO, env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "True"]
