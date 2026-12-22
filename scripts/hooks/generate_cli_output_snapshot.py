"""Write ``docs/generated/cli/representative-output.md`` from the CLI and stage it when it changed."""

import sys
from pathlib import Path

from generated_doc_staging import write_generated

from teatree.utils.django_bootstrap import ensure_django

OUTPUT = Path(__file__).resolve().parents[2] / "docs" / "generated" / "cli" / "representative-output.md"


def main() -> int:
    ensure_django()
    from teatree.cli.cli_output_snapshot import render_cli_output_snapshot

    write_generated(OUTPUT, render_cli_output_snapshot())
    return 0


if __name__ == "__main__":
    sys.exit(main())
