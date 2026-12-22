"""Write every FSM lifecycle diagram from its model.

For each spec in ``fsm_diagram_specs`` this writes ``docs/generated/diagrams/<slug>-lifecycle.md`` and splices the
same fenced block between the spec's markers in each consumer page, then stages what changed.
"""

import sys

import fsm_diagram_specs
from generated_doc_staging import write_generated

from teatree.core.diagrams import MarkerNotFoundError, inject_between_markers


def main() -> int:
    root = fsm_diagram_specs.repo_root()
    for spec in fsm_diagram_specs.specs():
        block = spec.block()
        write_generated(root / spec.canonical, spec.canonical_document(block))
        for rel in spec.consumers:
            path = root / rel
            try:
                text = inject_between_markers(
                    path.read_text(encoding="utf-8"), begin=spec.begin, end=spec.end, block=block
                )
            except MarkerNotFoundError as exc:
                print(f"ERROR: {rel} {exc}", file=sys.stderr)
                return 1
            write_generated(path, text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
