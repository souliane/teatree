"""Whether we are still a merge request's reviewer is one rule, asked by the one moved-head decision."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules, src_modules

HOME = "core/review/unasked_review.py"
LISTING = "loop/scanners/reviewer_prs.py"
ADMISSION = "core/review/pristine.py"
RE_REVIEW = "loop/scanners/reviewed_pr_head.py"
REQUEST_ADMISSION = "core/review/pr_open_state.py"
REVIEWER_KEYS = {"reviewers", "requested_reviewers", "assignees"}


def _named(modules: tuple[tuple[Path, ast.Module], ...], root: Path) -> dict[str, ast.Module]:
    return {str(path.relative_to(root)): tree for path, tree in modules}


def _calling(modules: dict[str, ast.Module], name: str) -> set[str]:
    return {
        module
        for module, tree in modules.items()
        if any(
            isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == name
            for node in ast.walk(tree)
        )
    }


def _defining(modules: dict[str, ast.Module], name: str) -> set[str]:
    return {
        module
        for module, tree in modules.items()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree))
    }


def _spelling_a_reviewer_key(modules: dict[str, ast.Module]) -> set[str]:
    return {
        module
        for module, tree in modules.items()
        if any(isinstance(node, ast.Constant) and node.value in REVIEWER_KEYS for node in ast.walk(tree))
    }


def _src() -> dict[str, ast.Module]:
    return _named(src_modules(), SRC_DIR)


def test_the_rule_is_defined_once_and_only_the_re_review_asks_it() -> None:
    modules = _src()

    assert _defining(modules, "named_reviewers") == {HOME}
    assert _defining(modules, "no_longer_reviewing") == {HOME}
    assert _calling(modules, "named_reviewers") == {HOME}
    assert _calling(modules, "no_longer_reviewing") == {RE_REVIEW}


def test_who_a_merge_request_names_is_read_only_by_the_rule() -> None:
    modules = {name: tree for name, tree in _src().items() if not name.startswith("backends/")}

    assert _calling(modules, "get_pr_review_request_logins") == {HOME, REQUEST_ADMISSION}
    assert LISTING not in _spelling_a_reviewer_key(modules)


def test_admission_and_the_head_watch_read_durable_hand_requests_from_the_same_rule() -> None:
    modules = _src()

    assert _defining(modules, "requested_by_hand") == {REQUEST_ADMISSION}
    assert _calling(modules, "requested_by_hand") == {HOME, REQUEST_ADMISSION}


def test_both_github_reviewer_lists_read_submitted_authors_through_one_reader() -> None:
    client = _src()["backends/github/client.py"]
    for fn in ast.walk(client):
        if isinstance(fn, ast.FunctionDef) and fn.name in {"get_pr_engaged_reviewers", "get_pr_review_request_logins"}:
            assert any(
                isinstance(node, ast.Call) and ast.unparse(node.func).endswith("ReviewerReads.engaged")
                for node in ast.walk(fn)
            ), fn.name


def test_who_is_ours_is_read_from_the_one_identity_set_inside_the_rule() -> None:
    modules = _src()

    assert HOME in _calling(modules, "self_identity_set")
    assert not {LISTING, ADMISSION, RE_REVIEW} & _calling(modules, "self_identity_set")


def test_the_scan_sees_a_second_home(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def named_reviewers(url):\n"
        "    named = host.get_pr_review_request_logins(pr_url=url)\n"
        "    ours = self_identity_set(url)\n"
        "    return [pr['assignees'], named, ours]\n"
        "no_longer_reviewing(ticket, host)\n",
        encoding="utf-8",
    )
    modules = _named(parsed_modules(tmp_path), tmp_path)

    assert _defining(modules, "named_reviewers") == {"planted.py"}
    assert _calling(modules, "get_pr_review_request_logins") == {"planted.py"}
    assert _calling(modules, "self_identity_set") == {"planted.py"}
    assert _calling(modules, "no_longer_reviewing") == {"planted.py"}
    assert _spelling_a_reviewer_key(modules) == {"planted.py"}
