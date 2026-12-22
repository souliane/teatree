"""Write the documentation inventories and refresh the generated blocks of the pages that carry them."""

import argparse
from pathlib import Path

import doc_inventories
from generated_doc_staging import write_generated


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    for name, text in doc_inventories.rendered_outputs(args.root).items():
        write_generated(args.root / name, text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
