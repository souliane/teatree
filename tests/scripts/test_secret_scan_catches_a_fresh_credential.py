# test-path: cross-cutting — runs scripts/hooks/gitleaks.py as wired; deploy_layout only names the planted path.
"""The commit hook, run exactly as configured, refuses a repo holding a fresh credential.

The command is read from where it is wired (the `gitleaks` hook of `.pre-commit-config.yaml`) and run in a scratch
repo carrying the repo's own scanner, config and ignore list, so a lost `--exit-code`, `--config` or rule set turns
this red. The token is assembled at run time: a literal one would be the very thing the hook refuses.
"""

import json
import os
import secrets
import shlex
import shutil
import string
import subprocess
from pathlib import Path

import pytest
import yaml

from teatree.agent_sandbox.credential_scan import IMAGE_TREE_FILES
from teatree.deploy_layout import DEPLOY_DIR
from tests._ci_workflows import REPO_ROOT

_PLANTED = f"{DEPLOY_DIR}/runtime.env"
_RULE = "gitlab-pat"
_LEAKS_FOUND = 1


def _fresh_gitlab_token() -> str:
    alphabet = string.ascii_letters + string.digits
    return "glp" + "at-" + "".join(secrets.choice(alphabet) for _ in range(20))


def _hook_command() -> list[str]:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    (entry,) = [hook["entry"] for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "gitleaks"]
    return shlex.split(entry)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=_env())


def _env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


@pytest.fixture
def scratch_repo(tmp_path: Path) -> Path:
    for relative in IMAGE_TREE_FILES:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / relative, tmp_path / relative)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "scan@example.invalid")
    _git(tmp_path, "config", "user.name", "scan")
    (tmp_path / DEPLOY_DIR).mkdir()
    return tmp_path


def _scan(repo: Path, command: list[str]) -> tuple[int, list[str]]:
    report = repo.parent / f"{repo.name}-report.json"
    result = subprocess.run(
        [*command, "--report-format", "json", "--report-path", str(report)],
        cwd=repo,
        capture_output=True,
        text=True,
        env=_env(),
        timeout=280,
        check=False,
    )
    findings = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else []
    return result.returncode, [finding["RuleID"] for finding in findings]


def _stage(repo: Path, text: str) -> None:
    (repo / _PLANTED).write_text(text, encoding="utf-8")
    _git(repo, "add", "--all")


@pytest.mark.timeout(300)
def test_a_fresh_credential_is_refused_and_a_clean_tree_passes(scratch_repo: Path) -> None:
    command = _hook_command()

    _stage(scratch_repo, "GITLAB_URL=https://gitlab.example.invalid\n")
    assert _scan(scratch_repo, command) == (0, [])

    _stage(scratch_repo, f"GITLAB_TOKEN={_fresh_gitlab_token()}\n")
    assert _scan(scratch_repo, command) == (_LEAKS_FOUND, [_RULE])
