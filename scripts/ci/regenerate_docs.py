"""Run every hook that writes a generated page, with staging off, and optionally fail when the tree changed.

A generator is a hook whose script writes through ``generated_doc_staging.write_generated``. The root config prek
selects supplies the generators and their commands. Such a hook stages its rewrite, which hides it from prek's check
for modified files; with staging off the rewrite stays in the work tree, where ``--check`` finds it, new pages included.
Each hook runs its configured command, including checks that report drift without rewriting files.

Run from the repository root: ``uv run python -m scripts.ci.regenerate_docs [--check]``.
"""

import argparse
import ast
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from scripts.hooks.generated_doc_staging import NO_STAGE_SETTING
from teatree.utils.prek_config import parsed_config, root_config

HOOK_SCRIPTS = "scripts/hooks/"
WRITER = "write_generated"


@dataclass(frozen=True)
class Generator:
    hook: str
    command: tuple[str, ...]


def _writes_generated(script: Path) -> bool:
    tree = ast.parse(script.read_text(encoding="utf-8"))
    return any(
        (isinstance(node, ast.Name) and node.id == WRITER) or (isinstance(node, ast.Attribute) and node.attr == WRITER)
        for node in ast.walk(tree)
    )


def hook_command(hook: dict) -> tuple[str, ...]:
    return (*shlex.split(hook["entry"]), *hook.get("args", []))


def generators(root: Path = Path()) -> list[Generator]:
    config = root_config(root)
    if config is None:
        msg = f"no prek configuration at {root}"
        raise FileNotFoundError(msg)
    found = []
    for repo in parsed_config(config.name, config.read_text(encoding="utf-8"))["repos"]:
        for hook in repo.get("hooks", []) if repo["repo"] == "local" else []:
            command = hook_command(hook)
            scripts = [root / token for token in command if token.startswith(HOOK_SCRIPTS) and token.endswith(".py")]
            if any(script.is_file() and _writes_generated(script) for script in scripts):
                found.append(Generator(hook["id"], command))
    return found


def _status() -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, check=True
    ).stdout


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail unless the tree is clean afterwards")
    args = parser.parse_args(argv)

    env = {**os.environ, NO_STAGE_SETTING: "1"}
    failed = []
    for generator in generators():
        print(f"regenerating: {generator.hook}", flush=True)
        if subprocess.run(generator.command, env=env, check=False).returncode != 0:
            failed.append(generator.hook)
    if failed:
        print(f"::error::these generators failed, each printed its own remedy above: {', '.join(failed)}")
        return 1
    if not args.check or not _status():
        return 0
    print("::error::the generated pages differ from what their generators write; run `uv run prek run --all-files`")
    subprocess.run(["git", "status", "--short", "--untracked-files=all"], check=False)
    subprocess.run(["git", "--no-pager", "diff", "--stat"], check=False)
    return 1


if __name__ == "__main__":
    sys.exit(main())
