"""The `ruff` an agent slot runs: the checkout's pinned ruff, writing only files the branch changed.

Reached as `ruff` and as `uv run ruff` (agent-bin/uv). It stops an accidental whole-package rewrite and is not a
sandbox: `.venv/bin/ruff`, `python -m ruff`, `uvx ruff` and a `uv run` naming options before `ruff` bypass it.
"""

import os
import subprocess  # noqa: S404 — starting the checkout's own ruff is this module's whole job
import sys
from collections.abc import Sequence
from pathlib import Path

from teatree.agent_sandbox.ruff_read_only import RUFF_READ_ONLY
from teatree.quality.changed_set import ChangedSetError, changed_paths
from teatree.utils.exit_status import exit_status
from teatree.utils.git_branch import resolve_diff_base
from teatree.utils.run import run_allowed_to_fail

PINNED_RUFF = Path(".venv") / "bin" / "ruff"
LINT_ROUTE = (
    "lint with `t3 teatree run lint` (it never writes); write only files your branch changed, "
    "each named on the command line, option values as --option=value"
)
_READ_SUBCOMMANDS = frozenset({"rule", "config", "linter", "analyze", "version", "help"})
_FIXES = frozenset({"--fix", "--fix-only", "--add-noqa"})
_READ_MODES = frozenset({"--diff", "--check"})
_PATH_WRITERS = frozenset({"--output-file", "-o", "--cache-dir"})
_READ_OPTIONS = frozenset(
    {
        *(RUFF_READ_ONLY, *_READ_MODES, "--help", "-h", "--version", "-V", "--color"),
        *("--unsafe-fixes", "--no-unsafe-fixes", "--show-fixes", "--no-show-fixes", "--ignore-noqa"),
        *("--output-format", "--target-version", "--line-length", "--preview", "--no-preview", "--extension"),
        *("--statistics", "--show-files", "--show-settings", "--select", "--ignore", "--extend-select"),
        *("--per-file-ignores", "--extend-per-file-ignores", "--fixable", "--unfixable", "--extend-fixable"),
        *("--exclude", "--extend-exclude", "--respect-gitignore", "--no-respect-gitignore", "--force-exclude"),
        *("--no-force-exclude", "--no-cache", "-n", "--stdin-filename", "--exit-zero", "-e"),
        *("--exit-non-zero-on-fix", "--exit-non-zero-on-format", "--range"),
        *("--verbose", "-v", "--quiet", "-q", "--silent", "-s"),
    }
)


_REPO_CONFIG_ONLY = frozenset({"--config", "--isolated"})
_VALUELESS = frozenset({"-h", "--help", "-V", "--version", "-v", "--verbose", "-q", "--quiet", "-s", "--silent"})
NO_CACHE = "--no-cache"


class WriteRefusedError(RuntimeError):
    pass


def pinned_ruff(start: Path) -> Path | None:
    return next((d / PINNED_RUFF for d in (start, *start.parents) if (d / PINNED_RUFF).is_file()), None)


def _option_name(arg: str) -> str:
    return arg.split("=", 1)[0]


def _written_by_options(words: list[str]) -> list[str]:
    paths = []
    for index, word in enumerate(words):
        name, has_value, value = word.partition("=")
        if name in _PATH_WRITERS:
            paths.append(value if has_value else (words[index + 1] if index + 1 < len(words) else "."))
    return paths


def _changed_files(top: Path) -> set[Path]:
    for base in (resolve_diff_base(str(top)), "HEAD"):
        try:
            return {Path(os.path.normpath(top / path)) for path in changed_paths(base, cwd=top).paths}
        except ChangedSetError:
            continue
    return set()


def _in_checkout(path: str, cwd: Path) -> Path:
    absolute = Path(os.path.normpath(cwd / path))
    return absolute.parent.resolve() / absolute.name


def _refuse_unless_changed(paths: list[str], cwd: Path) -> None:
    found = run_allowed_to_fail(["git", "rev-parse", "--show-toplevel"], expected_codes=None, cwd=cwd).stdout.strip()
    top = Path(found).resolve() if found else None
    changed = _changed_files(top) if top else set()

    def writable(path: str) -> bool:
        candidate = _in_checkout(path, cwd)
        return (
            top is not None
            and candidate.is_relative_to(top)
            and not candidate.is_symlink()
            and candidate.is_file()
            and candidate in changed
        )

    if outside := [path for path in paths if not writable(path)]:
        msg = f"ruff would write {', '.join(outside)}, which is not a file this branch changed; {LINT_ROUTE}"
        raise WriteRefusedError(msg)


def _refuse_unserved(args: list[str], at: int | None, options: list[str]) -> None:
    reading = at is not None and args[at] in _READ_SUBCOMMANDS
    if overridden := [arg for arg in options if _option_name(arg) in _REPO_CONFIG_ONLY]:
        msg = f"ruff {', '.join(overridden)} is refused in an agent slot: the repo's own config applies; {LINT_ROUTE}"
        raise WriteRefusedError(msg)
    listed = [arg for arg in args[:at] if arg.startswith("-")] if reading else options
    if unknown := [arg for arg in listed if _option_name(arg) not in _READ_OPTIONS | _FIXES | _PATH_WRITERS]:
        msg = f"ruff option {', '.join(unknown)} is not known to be safe in an agent slot; {LINT_ROUTE}"
        raise WriteRefusedError(msg)
    if at is not None and (leading := [arg for arg in args[:at] if arg not in _VALUELESS and "=" not in arg]):
        msg = f"ruff option {', '.join(leading)} before the subcommand is not served in an agent slot; {LINT_ROUTE}"
        raise WriteRefusedError(msg)
    if at is not None and args[at] not in {*_READ_SUBCOMMANDS, "check", "format"}:
        msg = f"`ruff {args[at]}` is not served in an agent slot; {LINT_ROUTE}"
        raise WriteRefusedError(msg)


def guarded(args: list[str], cwd: Path) -> list[str] | None:
    end = args.index("--") if "--" in args else len(args)
    at = next((i for i, arg in enumerate(args[:end]) if not arg.startswith("-")), None)
    options = [arg for arg in args[:end] if arg.startswith("-") and arg != "-"]
    _refuse_unserved(args, at, options)
    written = _written_by_options(args[:end])
    if at is not None and args[at] in {"check", "format"}:
        targets = [arg for arg in args[at + 1 : end] if not arg.startswith("-") or arg == "-"] + args[end + 1 :]
        toggles = [arg for arg in options if arg in {"--fix", "--fix-only", RUFF_READ_ONLY}]
        diffing = bool(_READ_MODES & set(options))
        if args[at] == "format":
            writes = not diffing
        else:
            writes = "--add-noqa" in options or bool(toggles and toggles[-1] != RUFF_READ_ONLY and not diffing)
        if writes and (links := [t for t in targets if t != "-" and _in_checkout(t, cwd).is_symlink()]):
            sys.stderr.write(f"ruff: skipping {', '.join(links)}: ruff writes only regular files, never a symlink\n")
            args = [arg for index, arg in enumerate(args) if index <= at or arg not in links]
            if not (targets := [t for t in targets if t not in links]):
                return None
        if writes:
            written += [t for t in targets if t != "-"] if targets else ["."]
        injected = [NO_CACHE] if {NO_CACHE, "-n"}.isdisjoint(options) else []
        injected += [RUFF_READ_ONLY] if args[at] == "check" and not toggles and not writes else []
        args = [*args[: at + 1], *injected, *args[at + 1 :]]
    if written:
        _refuse_unless_changed(written, cwd)
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cwd = Path.cwd()
    ruff = pinned_ruff(cwd)
    if ruff is None:
        sys.stderr.write(f"ruff: no {PINNED_RUFF} in this checkout; run `uv sync` so the repo's pinned ruff runs\n")
        return os.EX_USAGE
    try:
        served = guarded(args, cwd)
    except WriteRefusedError as refusal:
        sys.stderr.write(f"ruff: {refusal}\n")
        return os.EX_USAGE
    if served is None:
        return 0
    status = subprocess.run([str(ruff), *served], check=False).returncode  # noqa: S603 — no shell; the checkout's own ruff
    return exit_status(status)


if __name__ == "__main__":
    sys.exit(main())
