import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tests._django_child_env import child_django_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_ISOLATED_PREFIXES = ("T3_", "TEATREE_", "FACTORY_", "XDG_", "DJANGO_")


def isolated_env(base: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in base.items() if not key.startswith(_ISOLATED_PREFIXES)}


@dataclass(frozen=True, slots=True)
class RealCore:
    """The vendored t3 CLI run from this checkout against a scratch control DB, never the deployed one."""

    root: Path
    launcher: Path
    database_url: str

    @property
    def env(self) -> dict[str, str]:
        return {
            **child_django_env(self.database_url),
            "HOME": str(self.root),
            "XDG_DATA_HOME": str(self.root / "xdg"),
            "T3_LOOP_REGISTRY_DIR": str(self.root / "loop"),
            "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def run(self, *argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.launcher), *argv],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            cwd=REPO_ROOT,
            env={**isolated_env(os.environ), **self.env},
            timeout=100,
        )
