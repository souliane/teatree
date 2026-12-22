"""No text sent to a forge or a messenger says how many findings it leaves out: a finding is posted or not named."""

import ast
import re
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

_SENDS = re.compile(
    r"\b(?:route_forge_write|post_pr_comment|update_pr_comment|submit_pr_review|post_issue_comment|"
    r"post_reply|post_as_bot|notify_post)\b"
)
_LEFT_OUT_COUNT = re.compile(
    r"\{\}\s*(?:more|other|further|additional)?\s*(?:findings?|blockers?|nits?|points?|comments?)(?:\(s\))?\s+"
    r"(?:(?:are|were|is|was)\s+)?(?:not\s+(?:posted|shown|listed|included)|withheld|left\s+out|omitted|"
    r"kept\s+(?:off|back)|elided|hidden)",
    re.IGNORECASE,
)


def _texts(tree: ast.AST) -> list[str]:
    """Every string a module builds, with each formatted value shown as ``{}``."""
    built = [
        "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
    ]
    plain = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    return [*built, *plain]


def _offenders(root: Path) -> set[str]:
    found = set()
    for path in python_files(root):
        source = path.read_text(encoding="utf-8")
        if _SENDS.search(source) and any(_LEFT_OUT_COUNT.search(text) for text in _texts(ast.parse(source))):
            found.add(str(path.relative_to(root)))
    return found


def test_no_module_that_sends_text_builds_a_count_of_findings_left_out() -> None:
    assert _offenders(SRC_DIR) == set()


def test_the_scan_sees_a_count_of_findings_left_out(tmp_path: Path) -> None:
    (tmp_path / "poster.py").write_text(
        'host.post_pr_comment(body=f"{len(rest)} findings are not posted here")\n', encoding="utf-8"
    )
    (tmp_path / "second.py").write_text(
        'text = f"{count} more finding(s) withheld"\nroute_forge_write(text=text)\n', encoding="utf-8"
    )
    (tmp_path / "inside.py").write_text('brief = f"{left} other finding(s) are left out of this fix"\n', "utf-8")
    (tmp_path / "plain.py").write_text('host.post_pr_comment(body=f"{count} findings fixed")\n', encoding="utf-8")

    assert _offenders(tmp_path) == {"poster.py", "second.py"}
