from pathlib import Path

from teatree.instance_packages import INSTANCE_DIRS, JOINED_CORE_FILES

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "teatree"

# The moved suite's files, one per line: its plugin marks the test files, and core's scans skip them all.
MOVED_SUITE_FILES = frozenset(
    line for line in (REPO_ROOT / "tests" / "moved_suite_files.txt").read_text(encoding="utf-8").splitlines() if line
)
FACTORY_OWNED_DIRS = [
    *INSTANCE_DIRS,
    "evals/specs",
]
_SCRIPTS = [
    "ci/core_shards.py",
    "ci/deploy_init_skill_source.py",
    "ci/prek-fetch-hooks.sh",
    "hooks/check_no_instance_leak.py",
    "hooks/gitleaks.py",
    "hooks/check_ast_grep_rules.py",
    "hooks/generate_sbom.sh",
    "hooks/scan-pushed-commits.py",
]
_DOCS = [
    "intake-asks-before-it-starts",
    "local-stacks",
    "review-loop",
    "setting-decisions",
]
FACTORY_OWNED_FILES = frozenset(
    {
        ".ast-grep/blocking/forge-client-base-url-from-url-host.yml",
        *JOINED_CORE_FILES,
        *MOVED_SUITE_FILES,
        *(f"scripts/{name}" for name in _SCRIPTS),
        *(f"docs/{name}.md" for name in _DOCS),
    }
)


def _raise_scan_error(error: OSError) -> None:
    raise error


def python_files(root: Path) -> list[Path]:
    """Every ``*.py`` under *root*, sorted; a missing root or an unreadable directory raises rather than read empty."""
    return sorted(
        directory / name
        for directory, subdirectories, files in root.walk(on_error=_raise_scan_error)
        for name in (*subdirectories, *files)
        if name.endswith(".py")
    )


def core_files(root: Path, pattern: str | None = None) -> list[Path]:
    paths = python_files(root) if pattern is None else sorted(root.glob(pattern))
    return [path for path in paths if not is_factory_owned(path)]


def is_factory_owned(path: Path | str) -> bool:
    """Whether *path* is instance-owned code or prose, which core's own scans never judged.

    A path outside the repository is never instance-owned, so a scan of a planted tree stays a scan of that tree.
    """
    absolute = Path(path)
    if absolute.is_absolute():
        if not absolute.is_relative_to(REPO_ROOT):
            return False
        absolute = absolute.relative_to(REPO_ROOT)
    relative = absolute.as_posix()
    return relative in FACTORY_OWNED_FILES or any(
        relative == directory or relative.startswith(f"{directory}/") for directory in FACTORY_OWNED_DIRS
    )


def instance_sources(pattern: str = "*.py") -> list[Path]:
    """Every file matching *pattern* in the instance packages and the joined core files, which scans of them read."""
    found = {path for directory in INSTANCE_DIRS for path in (REPO_ROOT / directory).rglob(pattern)}
    found.update(path for path in (REPO_ROOT / name for name in JOINED_CORE_FILES) if path.match(pattern))
    return sorted(found)
