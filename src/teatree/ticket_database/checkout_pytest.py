"""How pytest runs in a checkout: the options its own pytest config admits, and a uv prefix that fills an empty env."""

import configparser
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from teatree.hooks._shell_lexer import split_words

# A project's pytest-dotenv files may name Docker-internal hosts; emptying the list lets the run's own DATABASE_URL win.
ENV_FILES_OVERRIDE = ("-o", "env_files=")
PYTEST_ADDOPTS = "PYTEST_ADDOPTS"
REUSE_DB = "--reuse-db"
CREATE_DB = "--create-db"
UV_LOCK = "uv.lock"
VENV = ".venv"
RESTART_OPTION = "--max-worker-restart"
# pytest reads the first of these it finds; a pytest.ini counts even without its section.
_PYTEST_CONFIGS = (
    ("pytest.toml", ""),
    (".pytest.toml", ""),
    ("pytest.ini", "pytest"),
    (".pytest.ini", "pytest"),
    ("pyproject.toml", ""),
    ("tox.ini", "pytest"),
    ("setup.cfg", "tool:pytest"),
)


def _ini_options(checkout: Path) -> tuple[Path | None, Mapping[str, object]]:
    for name, section in _PYTEST_CONFIGS:
        path = checkout / name
        if not path.is_file():
            continue
        if not section:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            if name != "pyproject.toml":
                return path, data.get("pytest", {})
            options = data.get("tool", {}).get("pytest", {})
            options = options.get("ini_options", options or None)
        else:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(path, encoding="utf-8")
            options = parser[section] if parser.has_section(section) else ({} if name.endswith("pytest.ini") else None)
        if options is not None:
            return path, options
    return None, {}


def pytest_config(checkout: Path, directory: Path, env: Mapping[str, str]) -> tuple[list[str], list[str]]:
    """Pin pytest to the same config we read, starting at the common parent of the named tests."""
    try:
        for folder in (directory, *directory.parents):
            path, options = _ini_options(folder)
            if path or folder == checkout:
                break
        flags = ["-c", str(path.relative_to(checkout))] if path else []
        flags.extend(("-o", "addopts="))
        if "env_files" in options:
            flags.extend(ENV_FILES_OVERRIDE)
        addopts = options.get("addopts", "")
        defaults = addopts if isinstance(addopts, list) else split_words(str(addopts))
        return flags, [*defaults, *split_words(env.get(PYTEST_ADDOPTS, ""))]
    except (OSError, ValueError, configparser.Error) as exc:
        msg = f"cannot read the checkout's pytest options: {exc}"
        raise ValueError(msg) from exc


def worker_restart_args(workers: int, options: Sequence[str]) -> list[str]:
    """A replacement worker gets a new ID whose database was never restored."""
    if not workers:
        return []
    for index, option in enumerate(options):
        key, separator, value = option.partition("=")
        if key != RESTART_OPTION:
            continue
        if not separator and index + 1 < len(options):
            value = options[index + 1]
        if value != "0":
            msg = f"remove {RESTART_OPTION}: replacement workers have no restored database"
            raise ValueError(msg)
    return [f"{RESTART_OPTION}=0"]


def has_django_database_options(help_output: str) -> bool:
    """Read the options registered in the target pytest session, including its plugin overrides."""
    options = {words[0] for line in help_output.splitlines() if (words := line.split(maxsplit=1))}
    return {REUSE_DB, CREATE_DB} <= options


def uv_run(checkout: Path) -> list[str]:
    standalone = not (checkout / UV_LOCK).is_file() and (checkout / VENV / "bin" / "pytest").is_file()
    return ["uv", "run", "--no-sync" if standalone else "--frozen"]
