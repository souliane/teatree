"""What a pushed text may contain is decided in one home: no second spelling of a scan marker, no second scanner."""

import ast
from pathlib import Path

from teatree.hooks.opaque_id import OPAQUE_ID_MARKER
from teatree.hooks.privacy_generic_detectors import PRIVACY_MARKER
from teatree.hooks.pushed_text import SECRET_SCAN_MARKER
from tests.conformance._one_home import files_carrying
from tests.conformance._src_tree import iter_all_parsed_modules

ROOT = Path(__file__).resolve().parents[2]


def _scanned() -> list[tuple[Path, ast.Module]]:
    return [(path, tree) for top in ("src", "scripts", "hooks") for path, tree in iter_all_parsed_modules(ROOT / top)]


_SCRIPT = ROOT / "scripts" / "privacy_scan.py"
_HOME = "src/teatree/hooks/pushed_text.py"


def _joined(node: ast.expr) -> str | None:
    """The text a string expression spells, its halves joined when it is spelled in two parts."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        halves = (_joined(node.left), _joined(node.right))
        return None if None in halves else "".join(str(half) for half in halves)
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def test_each_scan_marker_is_spelled_in_its_home_only() -> None:
    markers = {OPAQUE_ID_MARKER, PRIVACY_MARKER, SECRET_SCAN_MARKER}
    spelled = set()
    for path, tree in _scanned():
        prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        texts = (_joined(node) for node in ast.walk(tree) if isinstance(node, ast.expr) and id(node) not in prose)
        spelled |= {
            f"{path.relative_to(ROOT)}:{marker}" for text in texts if text for marker in markers if marker in text
        }

    assert spelled == {
        f"src/teatree/hooks/opaque_id.py:{OPAQUE_ID_MARKER}",
        f"src/teatree/hooks/privacy_generic_detectors.py:{PRIVACY_MARKER}",
        f"src/teatree/hooks/pushed_text.py:{SECRET_SCAN_MARKER}",
    }


def test_the_privacy_scan_script_reads_pushed_text_through_the_home_only() -> None:
    hooks = {
        node.module
        for node in ast.walk(ast.parse(_SCRIPT.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("teatree.")
    }

    assert hooks == {"teatree.hooks.commit_objects", "teatree.hooks.pushed_text"}


def test_a_marked_line_is_read_and_refused_in_the_home_only() -> None:
    naming = {
        path.relative_to(ROOT).as_posix()
        for path, tree in _scanned()
        for node in ast.walk(tree)
        if "SECRET_SCAN_MARKER" in {getattr(node, "id", None), getattr(node, "attr", None), getattr(node, "name", None)}
    }

    assert naming == {_HOME}
    assert files_carrying(("carries the inline",)) == {_HOME}
