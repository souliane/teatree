"""Local pytest runs are serial unless a run opts in to workers, and then at most a few.

One place decides how many xdist workers a local ``-n auto`` gets:
``teatree.quality.pytest_resource_contract.bounded_auto_workers``, with the one ceiling
``LOCAL_MAX_TEST_WORKERS`` beside it. The default ``addopts`` asks for no workers, no
dev script or agent-facing text asks for ``-n auto`` or more than that ceiling, and only a
CI job whose pod is sized for the run passes an explicit ``-n`` equal to its CPU limit.
"""

import re
import tomllib
from pathlib import Path

import pytest

from teatree.agents._runner_env import XDIST_WORKERS_VAR, with_test_worker_cap
from teatree.quality.local_verification import instruction_pages
from teatree.quality.pytest_resource_contract import LOCAL_MAX_TEST_WORKERS, bounded_auto_workers
from teatree.utils import ram_scope
from teatree.utils.ram_scope import RamHeadroom

_REPO = Path(__file__).resolve().parents[2]

_AUTO = re.compile(r"(?:-n|--numprocesses)[ =]?(?:auto|logical)\b")
_WORKER_COUNT = re.compile(r"(?:^|(?<!nice)\s)(?:-n|--numprocesses)[ =]?(\d+)\b")
_ENV_COUNT = re.compile(rf"{XDIST_WORKERS_VAR}(?:=|:-)(\d+)")
_PYTEST = re.compile(r"\bpytest\b")


def _code_surfaces() -> list[Path]:
    globs = ("dev/**/*.sh", "scripts/**/*.py", "scripts/**/*.sh", "hooks/**/*.py", "hooks/**/*.sh")
    files = [path for pattern in globs for path in _REPO.glob(pattern)]
    return sorted({*files, *_REPO.glob(".pre-commit-config*.yaml")})


def _text_surfaces() -> list[Path]:
    return sorted({*instruction_pages(_REPO), *_REPO.glob("skills/**/*.md"), *_REPO.glob("tests/*.md")})


def _code_lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]


def _offences(lines: list[str]) -> list[str]:
    found = []
    for line in lines:
        counts = [int(count) for count in _ENV_COUNT.findall(line)]
        if _PYTEST.search(line):
            counts += [int(count) for count in _WORKER_COUNT.findall(line)]
        if _AUTO.search(line) or any(count > LOCAL_MAX_TEST_WORKERS for count in counts):
            found.append(line.strip())
    return found


def test_the_default_addopts_ask_for_no_workers() -> None:
    addopts = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"][
        "addopts"
    ]
    tokens = addopts.split()

    assert not {"-n", "--numprocesses", "--dist"} & set(tokens)
    assert not [token for token in tokens if token.startswith(("-n", "--numprocesses=", "--dist="))]


@pytest.mark.parametrize("path", [*_code_surfaces(), *_text_surfaces()], ids=lambda path: str(path.relative_to(_REPO)))
def test_no_local_surface_asks_for_automatic_or_many_workers(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.suffix == ".md" else _code_lines(path)

    assert _offences(lines) == [], (
        f"{path.relative_to(_REPO)}: run serially, or with -n {LOCAL_MAX_TEST_WORKERS} at most"
    )


def test_the_scan_recognises_what_it_forbids() -> None:
    assert _offences(
        ["uv run pytest -n auto tests/x.py", "pytest -n 4 x", "PYTEST_XDIST_AUTO_NUM_WORKERS=4 pytest"]
    ) == [
        "uv run pytest -n auto tests/x.py",
        "pytest -n 4 x",
        "PYTEST_XDIST_AUTO_NUM_WORKERS=4 pytest",
    ]
    assert _offences(["nice -n 15 uv run pytest -n 0 x", "pytest -n 2 x", "nice -n 5 make"]) == []


def test_bounded_auto_workers_is_one_without_an_explicit_request() -> None:
    assert bounded_auto_workers(explicit=None) == 1
    assert bounded_auto_workers(explicit="") == 1
    assert bounded_auto_workers(explicit="not a number") == 1


@pytest.mark.parametrize("explicit", ["2", "6"])
def test_bounded_auto_workers_honours_an_explicit_request(explicit: str) -> None:
    assert bounded_auto_workers(explicit=explicit) == int(explicit)


def test_the_governor_exports_at_most_the_local_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    roomy = RamHeadroom(available_mib=256 * 1024, cgroup_limit_mib=None, host_available_mib=256 * 1024)
    monkeypatch.setattr(ram_scope, "read_ram_headroom", lambda: roomy)

    capped = with_test_worker_cap(None, active_agents=1)

    assert capped is not None
    assert 1 <= int(capped[XDIST_WORKERS_VAR]) <= LOCAL_MAX_TEST_WORKERS == 2
