"""Load ``teatree.settings`` in a fresh interpreter: it reads the environment once, at import."""

import json
import os
import subprocess
import sys

from teatree.generation import PRIMARY_PROOF_VARIABLES

_READ = "import json\nfrom teatree import settings\nprint(json.dumps({{n: getattr(settings, n) for n in {names!r}}}))"


def _child(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    kept = {key: value for key, value in os.environ.items() if not key.startswith("FACTORY_")}
    child_env = kept | {key: os.environ[key] for key in PRIMARY_PROOF_VARIABLES if key in os.environ} | env
    return subprocess.run(argv, check=False, capture_output=True, text=True, env=child_env, timeout=120)


def import_settings(*names: str, prelude: str = "", **env: str) -> subprocess.CompletedProcess[str]:
    """Import with every ``FACTORY_*`` setting cleared and *env* set; the last output line is *names* as JSON."""
    return _child([sys.executable, "-c", f"{prelude}\n{_READ.format(names=names)}"], env)


def settings_values(*names: str, prelude: str = "", **env: str) -> dict[str, object]:
    result = import_settings(*names, prelude=prelude, **env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def run_django(*argv: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run ``django-admin`` on ``teatree.settings`` with every ``FACTORY_*`` setting cleared and *env* set."""
    return _child([sys.executable, "-m", "django", *argv], {"DJANGO_SETTINGS_MODULE": "teatree.settings", **env})
