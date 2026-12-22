"""The reporting test double has one home, ``tests/teatree_core/_reporting_surface.py``, and every call fits it.

A second recording Sentry transport is a copy that drifts. A call to ``open_surface`` that does not bind to its real
signature is the drift that broke the ask-ladder tests once, so it is read here before any test runs it.

The double leaves no client behind: a client left in the process keeps the Django integration on, and every signal
receiver call after it opens a span, which made a later migration in the same process several times slower.
"""

import ast
import inspect
from pathlib import Path

import sentry_sdk

from tests.conformance._src_tree import parsed_file, python_files, walk_nodes
from tests.teatree_core import _reporting_surface

ROOT = Path(__file__).resolve().parents[2]
SUITES = (ROOT / "tests",)
HOME = Path(_reporting_surface.__file__).resolve()
SUITE_BOUNDARY: frozenset[Path] = frozenset()
SIGNATURE = inspect.signature(_reporting_surface.open_surface)


def _subclasses_transport(node: ast.AST) -> bool:
    if not isinstance(node, ast.ClassDef):
        return False
    return any(
        (isinstance(base, ast.Name) and base.id == "Transport")
        or (isinstance(base, ast.Attribute) and base.attr == "Transport")
        for base in node.bases
    )


def _misfits_the_signature(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open_surface"):
        return False
    try:
        SIGNATURE.bind(*node.args, **{keyword.arg: None for keyword in node.keywords if keyword.arg})
    except TypeError:
        return True
    return False


def _strays(*roots: Path, home: Path = HOME, excused: frozenset[Path] = SUITE_BOUNDARY) -> list[str]:
    found = []
    for root in roots:
        for path in python_files(root):
            resolved = path.resolve()
            for node in walk_nodes(parsed_file(path)):
                second_copy = _subclasses_transport(node) and resolved != home and resolved not in excused
                if second_copy or _misfits_the_signature(node):
                    found.append(f"{path.relative_to(root)}:{node.lineno}")
    return found


def test_no_test_keeps_its_own_reporting_double_or_misfits_the_shared_one() -> None:
    assert _strays(*SUITES) == []


def test_the_scan_sees_a_planted_transport(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "from sentry_sdk.transport import Transport\n\n\nclass Copy(Transport):\n    pass\n", encoding="utf-8"
    )

    assert _strays(tmp_path) == ["planted.py:4"]


def test_the_scan_sees_a_call_the_signature_refuses(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def f(monkeypatch):\n    return open_surface(monkeypatch)\n", encoding="utf-8"
    )

    assert _strays(tmp_path) == ["planted.py:2"]


def test_the_home_keeps_its_transport(tmp_path: Path) -> None:
    home = tmp_path / "home.py"
    home.write_text("class Recorder(Transport):\n    pass\n", encoding="utf-8")

    assert _strays(tmp_path, home=home.resolve()) == []


def _bare_inits(*roots: Path) -> list[str]:
    found = []
    for root in roots:
        for path in python_files(root):
            for node in walk_nodes(parsed_file(path)):
                is_init = (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "init"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "sentry_sdk"
                )
                if is_init and not node.args and not node.keywords:
                    found.append(f"{path.relative_to(root)}:{node.lineno}")
    return found


def test_the_double_leaves_no_client_behind() -> None:
    for _clock, _recorder in _reporting_surface.open_surface():
        assert sentry_sdk.get_client().is_active()

    assert not sentry_sdk.get_client().is_active()


def test_no_test_resets_the_client_with_a_bare_init() -> None:
    assert _bare_inits(*SUITES) == []


def test_the_scan_sees_a_planted_bare_init(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text("import sentry_sdk\n\nsentry_sdk.init()\n", encoding="utf-8")

    assert _bare_inits(tmp_path) == ["planted.py:3"]
