import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

PYPROJECT = '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
# Never skips under CI: pytest-overlay syncs the mutation group, and a missing mutmut there must fail, not pass quietly.
needs_mutmut = pytest.mark.skipif(
    importlib.util.find_spec("mutmut") is None and not os.environ.get("CI"),
    reason="needs mutmut from the opt-in mutation group: uv sync --locked --group mutation",
)
# The machine's git config (url rewrites, credential helpers) must never reach a fixture push or fetch.
_ISOLATED_GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: Path, *args: str, global_config: Path | None = None) -> str:
    command = ["git", "-c", "user.name=maker", "-c", "user.email=maker@example.com", *args]
    env = {**os.environ, **_ISOLATED_GIT_ENV}
    if global_config is not None:
        env["GIT_CONFIG_GLOBAL"] = str(global_config)
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True, env=env).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str = "work") -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def feature_branch(root: Path, trunk: dict[str, str], head: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-b", "main")
    git(root, "update-ref", "refs/remotes/origin/main", commit(root, trunk, "base"))
    git(root, "checkout", "-b", "feature")
    if head:
        commit(root, head)
    return root
