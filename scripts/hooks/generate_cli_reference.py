"""Write ``docs/generated/cli-reference.md`` from the live ``t3`` command tree and stage it.

The render walks the Typer app in-process and is byte-identical across machines (pinned width, no inherited tty or
COLUMNS, home paths folded to ``~``). An argument names another output path, which is written and never staged.
"""

import sys
from pathlib import Path

from generated_doc_staging import write_generated

from teatree.utils.django_bootstrap import ensure_django

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "generated" / "cli-reference.md"


def render() -> str:
    ensure_django()
    from teatree.cli import assemble_front_door_app
    from teatree.cli_reference import render_cli_reference_deterministic

    return render_cli_reference_deterministic(assemble_front_door_app())


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        write_generated(DEFAULT_OUTPUT, render())
        return 0
    output = Path(args[0])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
