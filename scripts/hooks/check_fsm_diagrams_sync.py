"""Fail when an FSM lifecycle diagram drifts from its model.

Re-renders each spec's block in memory and compares it with the canonical page and every consumer page; the fix
is to run ``generate_fsm_diagrams.py`` and stage the result.
"""

import sys

import fsm_diagram_specs

from teatree.core.diagrams import extract_between_markers


def find_drift(expected_block: str, consumers: dict[str, str], *, begin: str, end: str) -> list[str]:
    return [
        name
        for name, text in consumers.items()
        if extract_between_markers(text, begin=begin, end=end) != expected_block
    ]


def main() -> int:
    root = fsm_diagram_specs.repo_root()
    drifted: list[str] = []
    for spec in fsm_diagram_specs.specs():
        pages = (spec.canonical, *spec.consumers)
        consumers = {str(rel): (root / rel).read_text(encoding="utf-8") for rel in pages if (root / rel).is_file()}
        missing = [str(rel) for rel in pages if str(rel) not in consumers]
        drifted.extend(missing)
        drifted.extend(find_drift(spec.block(), consumers, begin=spec.begin, end=spec.end))
    if not drifted:
        return 0
    print("An FSM lifecycle diagram is out of sync with its model. Regenerate and stage it:")
    print("  uv run python scripts/hooks/generate_fsm_diagrams.py")
    for name in drifted:
        print(f"  drift in: {name}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
