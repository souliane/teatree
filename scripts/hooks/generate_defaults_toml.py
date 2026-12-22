"""Check the generated defaults against their setting declarations.

The hook and CI report drift with a unified diff and exit 1. Run with
``--write`` to regenerate and stage defaults.toml, the statusline defaults and declared_keys.txt.
"""

import argparse
import difflib
import subprocess
import sys
from pathlib import Path

import generated_doc_staging

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from teatree.config import LOOP_CADENCE_SECONDS
from teatree.config.cold_defaults import DEFAULTS_TOML
from teatree.config.declaration import render_keys_manifest, validate_manifest_history
from teatree.config.declared_defaults import render_defaults_file
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS

STATUSLINE_SH = Path(__file__).resolve().parents[2] / "hooks" / "scripts" / "statusline.sh"
DECLARED_KEYS = DEFAULTS_TOML.with_name("declared_keys.txt")
_ROOT = Path(__file__).resolve().parents[2]


def committed_manifest() -> str:
    relative = DECLARED_KEYS.relative_to(_ROOT).as_posix()
    listing = subprocess.run(
        ["git", "-C", str(_ROOT), "ls-tree", "--name-only", "HEAD", "--", relative],
        capture_output=True,
        text=True,
        check=True,
    )
    if not listing.stdout.strip():
        return ""
    return subprocess.run(
        # ``./`` makes the path relative to ``_ROOT``, which is a subdirectory of the repository when core is vendored.
        ["git", "-C", str(_ROOT), "cat-file", "blob", f"HEAD:./{relative}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


_DEFAULTS_BEGIN = "# BEGIN GENERATED: statusline defaults"
_DEFAULTS_END = "# END GENERATED: statusline defaults"


def render_statusline_defaults(text: str) -> str:
    if text.count(_DEFAULTS_BEGIN) != 1 or text.count(_DEFAULTS_END) != 1:
        message = "statusline defaults markers must each occur once"
        raise ValueError(message)
    start = text.index(_DEFAULTS_BEGIN)
    end = text.index(_DEFAULTS_END) + len(_DEFAULTS_END)
    if start >= end:
        message = "statusline defaults markers are out of order"
        raise ValueError(message)
    lines = (_DEFAULTS_BEGIN, f"_CADENCE_DEFAULT={LOOP_CADENCE_SECONDS}", _DEFAULTS_END)
    return text[:start] + "\n".join(lines) + text[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite and stage the file instead of reporting drift")
    args = parser.parse_args(argv)

    defaults_text = DEFAULTS_TOML.read_text(encoding="utf-8")
    statusline_text = STATUSLINE_SH.read_text(encoding="utf-8")
    keys_text = DECLARED_KEYS.read_text(encoding="utf-8") if DECLARED_KEYS.exists() else ""
    validate_manifest_history(committed_manifest(), keys_text)
    changes = [
        (DEFAULTS_TOML, defaults_text, render_defaults_file(defaults_text)),
        (STATUSLINE_SH, statusline_text, render_statusline_defaults(statusline_text)),
        (DECLARED_KEYS, keys_text, render_keys_manifest(keys_text, ALL_KNOWN_CONFIG_SETTINGS)),
    ]
    drifted = [(path, before, after) for path, before, after in changes if before != after]
    if not drifted:
        return 0
    if args.write:
        for path, _before, after in drifted:
            generated_doc_staging.write_generated(path, after)
        return 0
    print("generated defaults have drifted from the declarations that state their values.")
    print("Regenerate and stage it:")
    print("  uv run python scripts/hooks/generate_defaults_toml.py --write")
    for path, before, after in drifted:
        sys.stdout.writelines(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                str(path),
                f"declared {path}",
            )
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
