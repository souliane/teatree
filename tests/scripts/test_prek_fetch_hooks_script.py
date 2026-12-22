"""The cold-start fallback for the prek hook store: bounded retry, then a named refusal.

The cached store removes the github.com fetch from every
warm run, but a first run on a new cache key — or a new runner — still has to clone
once, and that is the request github.com refuses under load. Its own message says what
to do ("Please retry later or authenticate"), and authenticating needs a credential
this project has no way to provision, so retrying is the whole fallback.

What the retry must NOT become is a way to make the failure quiet. On exhaustion the
runner exits non-zero and says the fetch was refused, because a
refused clone presented as a lint verdict leaves a reader unable to tell that the branch is fine.

The stubs below are on PATH rather than mocked, so what is measured is the script as CI
runs it. ``sleep`` is stubbed to a no-op purely so the backoff costs the suite nothing.
"""

import os
import subprocess
from pathlib import Path
from string import Template

import pytest

from tests._ci_workflows import REPO_ROOT

RUNNER = REPO_ROOT / "scripts" / "ci" / "prek-fetch-hooks.sh"

#: The script's own bound. Stated here so the exhaustion test measures a fixed ceiling
#: rather than whatever the script currently does.
MAX_ATTEMPTS = 4


def _stub_path(tmp_path: Path, failures: int) -> Path:
    """A PATH dir whose ``uv`` fails *failures* times, then succeeds, logging every call."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >>"{tmp_path}/calls"\n'
        f'attempt=$(wc -l <"{tmp_path}/calls")\n'
        f'if [ "$attempt" -le {failures} ]; then\n'
        '  echo "error: Failed to init hooks" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    sleep = bin_dir / "sleep"
    sleep.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)

    (tmp_path / "calls").touch()
    return bin_dir


def _run(tmp_path: Path, failures: int, *args: str) -> subprocess.CompletedProcess[str]:
    bin_dir = _stub_path(tmp_path, failures)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return subprocess.run(["bash", str(RUNNER), *args], capture_output=True, text=True, env=env, check=False)


def _calls(tmp_path: Path) -> list[str]:
    return (tmp_path / "calls").read_text(encoding="utf-8").splitlines()


def test_a_served_fetch_costs_one_attempt(tmp_path: Path) -> None:
    result = _run(tmp_path, 0, "--config", ".pre-commit-config.yaml")

    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path) == ["run prek install-hooks --config .pre-commit-config.yaml"]


@pytest.mark.parametrize("failures", [1, MAX_ATTEMPTS - 1])
def test_a_refused_fetch_is_retried_until_it_is_served(tmp_path: Path, failures: int) -> None:
    result = _run(tmp_path, failures, "--config", ".pre-commit-config.yaml")

    assert result.returncode == 0, result.stderr
    assert len(_calls(tmp_path)) == failures + 1


def test_the_bound_holds_and_the_refusal_names_itself(tmp_path: Path) -> None:
    result = _run(tmp_path, MAX_ATTEMPTS + 10, "--config", ".pre-commit-config.yaml")

    assert result.returncode == 1
    assert len(_calls(tmp_path)) == MAX_ATTEMPTS
    assert "NOT A LINT RESULT" in result.stderr


def _banner_as_written() -> str:
    script = RUNNER.read_text(encoding="utf-8")
    body = script.split("<<EOF\n", 1)[1].split("\nEOF\n", 1)[0]
    return Template(body).safe_substitute(MAX_ATTEMPTS=MAX_ATTEMPTS).replace("\\`", "`").replace("\\$", "$")


def test_the_refusal_banner_is_text_not_shell(tmp_path: Path) -> None:
    """The banner heredoc is unquoted, so anything quoted in it must be escaped.

    ``${MAX_ATTEMPTS}`` has to expand, which rules out quoting the delimiter — so a backtick
    or a ``$`` in the text is the author's to escape. Unescaped, the shell RUNS it and
    substitutes it away, so the banner must reach stderr exactly as the script writes it.
    """
    result = _run(tmp_path, MAX_ATTEMPTS + 10, "--config", ".pre-commit-config.yaml")

    assert "command not found" not in result.stderr, f"the banner heredoc executed part of itself: {result.stderr!r}"
    assert _banner_as_written() in result.stderr, f"the shell rewrote the banner: {result.stderr!r}"


def test_every_attempt_carries_the_callers_arguments(tmp_path: Path) -> None:
    """A retry that dropped the scoping flags would fetch the wrong project's hooks."""
    _run(tmp_path, MAX_ATTEMPTS + 10, "--config", ".pre-commit-config.yaml")

    assert _calls(tmp_path) == ["run prek install-hooks --config .pre-commit-config.yaml"] * MAX_ATTEMPTS
