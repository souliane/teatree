"""Fail when a documentation inventory or generated block differs from what the sources render (read from the index)."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import doc_inventories

from teatree.utils.work_tree import resolve


def find_drift(root: Path) -> list[str]:
    worktree = resolve(root)
    with TemporaryDirectory(prefix="teatree-doc-inventories-") as directory:
        worktree.run("checkout-index", "--all", f"--prefix={directory}/")
        snapshot = Path(directory) / worktree.prefix
        return [
            path
            for path, expected in doc_inventories.rendered_outputs(snapshot).items()
            if not (snapshot / path).is_file() or (snapshot / path).read_text(encoding="utf-8") != expected
        ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    try:
        drift = find_drift(args.root)
    except (OSError, ValueError) as exc:
        print(f"Documentation inventory check failed: {exc}")
        return 1
    for path in drift:
        print(f"Generated documentation drift: {path}; run scripts/hooks/generate_doc_inventories.py and stage it")
    return int(bool(drift))


if __name__ == "__main__":
    raise SystemExit(main())
