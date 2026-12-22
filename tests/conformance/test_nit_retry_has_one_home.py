"""Which nit publication is owed, who retries it, the notice key and its refusal kind each have one home module."""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
OWED_HOME = "teatree/core/review/nit_retry.py"
RETRIER_HOME = "teatree/core/review/nit_publish.py"
NOTICE_HOME = "teatree/core/review/verdict_findings_notice.py"
OWED = frozenset({"pending", "failed"})
RETRIER_WORDS = ("merge gate retries", "review-done scan retries", "deferred to the merge gate")
NOTICE_KEY = "review-hold-"
NOTICE_CALLS = frozenset({"tell_owner_of_hold", "tell_owner_once_per_refusal_kind"})
_COLLECTIONS = (ast.Set, ast.Tuple, ast.List)


def _texts(node: ast.AST) -> list[str]:
    return [found.value for found in ast.walk(node) if isinstance(found, ast.Constant) and isinstance(found.value, str)]


def _names_the_owed_statuses(node: ast.AST) -> bool:
    return isinstance(node, _COLLECTIONS) and {
        element.value for element in node.elts if isinstance(element, ast.Constant)
    } == set(OWED)


def _digests_a_refusal(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in NOTICE_CALLS):
        return False
    refusals = (keyword.value for keyword in node.keywords if keyword.arg == "refusal")
    return any(isinstance(part, ast.Call) for refusal in refusals for part in ast.walk(refusal))


def _copies(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        tree = parsed_file(path)
        if relative != OWED_HOME and any(map(_names_the_owed_statuses, ast.walk(tree))):
            found.append(f"{relative}: the owed statuses")
        if relative != RETRIER_HOME and any(words in text for text in _texts(tree) for words in RETRIER_WORDS):
            found.append(f"{relative}: who retries a nit")
        if relative != NOTICE_HOME and NOTICE_KEY in _texts(tree):
            found.append(f"{relative}: the notice key")
        if relative != NOTICE_HOME and any(map(_digests_a_refusal, ast.walk(tree))):
            found.append(f"{relative}: the refusal kind")
    return found


def test_no_module_but_the_homes_decides_an_owed_nit_its_retrier_or_its_notice_key() -> None:
    assert _copies(SRC) == []


def test_the_scan_sees_each_second_copy(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'OWED = {"failed", "pending"}\n'
        'REASON = "held; the merge gate retries it"\n'
        'def key(state, pk):\n    return f"review-hold-{state}:{pk}"\n'
        'SCHEMA = ["green", "pending", "failed"]\n',
        encoding="utf-8",
    )
    (tmp_path / "reason.py").write_text(
        'tell_owner_of_hold(verdict, headline, state="withheld", refusal=outcome.blocked_reason)\n', encoding="utf-8"
    )
    (tmp_path / "caller.py").write_text(
        'tell_owner_of_hold(verdict, headline, state="withheld", refusal=type(failure).__name__)\n', encoding="utf-8"
    )

    assert _copies(tmp_path) == [
        "caller.py: the refusal kind",
        "second.py: the owed statuses",
        "second.py: who retries a nit",
        "second.py: the notice key",
    ]
