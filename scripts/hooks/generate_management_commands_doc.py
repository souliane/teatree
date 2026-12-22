"""Write ``docs/generated/management-commands.md`` from the live command registry and stage it when it changed."""

import sys
from pathlib import Path

from generated_doc_staging import write_generated

from teatree.utils.django_bootstrap import ensure_django

OUTPUT = Path(__file__).resolve().parents[2] / "docs" / "generated" / "management-commands.md"


def main() -> int:
    ensure_django()
    from teatree.core.management.commands_doc import render_markdown, teatree_commands

    markdown = render_markdown(teatree_commands())
    write_generated(OUTPUT, markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
