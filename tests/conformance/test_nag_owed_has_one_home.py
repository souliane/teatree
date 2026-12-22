"""Whether reviewers may be tagged again has one home: ``teatree.core.review.nag_owed``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/review/nag_owed.py"
RE_ASKERS = (
    "teatree/loop/scanners/review_nag.py",
    "teatree/loop/scanners/review_request_resume.py",
    "teatree/loop/scanners/mr_triage_scan.py",
)
FORGE_STATE_READS = frozenset(
    {"get_pr_open_state", "fetch_pr_draft_state", "get_mr_approvals", "list_pr_review_activity"}
)
STANDING_REVIEW_READERS = (
    HOME,
    "teatree/backends/github/pull_detail.py",
    "teatree/backends/github/pr_reads.py",
    "teatree/backends/github/payloads.py",
    "teatree/cli/review/run_github.py",
)
DRAFT_READERS = ("teatree/loop/scanners/github_replay.py",)
STATE_HOME = "teatree/core/review/standing_reviews.py"
REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"})


def _review_state_sets(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in python_files(root)
        if str(path.relative_to(root)) != STATE_HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Set | ast.Tuple | ast.List)
        and len(REVIEW_STATES & {element.value for element in node.elts if isinstance(element, ast.Constant)}) > 1
    ]


def _reads_a_review_state(node: ast.AST) -> bool:
    return any(
        (isinstance(part, ast.Call) and isinstance(part.func, ast.Name) and part.func.id == "review_state")
        or (isinstance(part, ast.Constant) and part.value == "state")
        for part in ast.walk(node)
    )


def _review_state_literal_compares(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{node.lineno}"
        for path in python_files(root)
        if str(path.relative_to(root)) != STATE_HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Compare)
        and _reads_a_review_state(node)
        and any(
            isinstance(part, ast.Constant) and part.value in REVIEW_STATES for part in (node.left, *node.comparators)
        )
    ]


def _forge_state_calls(path: Path) -> set[str]:
    return {
        node.func.attr
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in FORGE_STATE_READS
    }


def _review_activity_readers(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in python_files(root)
        if "list_pr_review_activity" in _forge_state_calls(path) and "backends" not in path.relative_to(root).parts
    ]


def test_the_re_askers_read_no_forge_state_of_their_own() -> None:
    assert {asker: _forge_state_calls(SRC / asker) for asker in RE_ASKERS} == {asker: set() for asker in RE_ASKERS}


def test_only_the_home_reads_reviewer_activity() -> None:
    assert _review_activity_readers(SRC) == [HOME]


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "kept.py").write_text("host.list_pr_review_activity(repo=r, pr_iid=1)\n", encoding="utf-8")
    (tmp_path / "copied.py").write_text("host.get_mr_approvals(repo=r, pr_iid=1)\n", encoding="utf-8")
    (tmp_path / "backends").mkdir()
    (tmp_path / "backends" / "client.py").write_text("self.list_pr_review_activity(repo=r, pr_iid=1)\n")

    assert _forge_state_calls(tmp_path / "copied.py") == {"get_mr_approvals"}
    assert _review_activity_readers(tmp_path) == ["kept.py"]


def test_reminders_and_reactions_read_the_same_forge_head() -> None:
    for module in (HOME, "teatree/core/review/review_flow_state.py"):
        parsed = ast.parse((SRC / module).read_text())
        assert any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "read_forge_head"
            for n in ast.walk(parsed)
        ), module


def test_github_commit_votes_and_reminder_activity_share_standing_reviews() -> None:
    for module in STANDING_REVIEW_READERS:
        parsed = ast.parse((SRC / module).read_text(encoding="utf-8"))
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "standing_reviews"
            for node in ast.walk(parsed)
        ), module


def test_no_review_reader_compares_against_the_draft_or_comment_state() -> None:
    for module in (*STANDING_REVIEW_READERS, *DRAFT_READERS):
        compared = {
            operand.value
            for node in ast.walk(ast.parse((SRC / module).read_text(encoding="utf-8")))
            if isinstance(node, ast.Compare)
            for operand in (node.left, *node.comparators)
            if isinstance(operand, ast.Constant)
        }
        assert compared.isdisjoint({"PENDING", "COMMENTED"}), module


def test_only_standing_reviews_spells_a_set_of_review_states() -> None:
    assert _review_state_sets(SRC) == []


def test_the_scan_sees_a_set_of_review_states(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        'BARE = {"APPROVED", "DISMISSED"}\nONE = {"APPROVED", "merged"}\n', encoding="utf-8"
    )

    assert _review_state_sets(tmp_path) == ["copied.py:1"]


def test_only_standing_reviews_compares_a_review_state_with_its_word() -> None:
    assert _review_state_literal_compares(SRC) == []


def test_the_scan_sees_a_review_state_compared_with_its_word(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        'a = review_state(n) == "CHANGES_REQUESTED"\n'
        'b = n.get("state") == "APPROVED"\n'
        'c = d.get("reviewDecision") == "APPROVED"\n',
        encoding="utf-8",
    )

    assert _review_state_literal_compares(tmp_path) == ["copied.py:1", "copied.py:2"]
