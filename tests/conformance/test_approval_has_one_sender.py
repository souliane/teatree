"""A merge request's approval endpoint is built in one place, the sender that reads the merge request open first.

Every way of approving (the writer's verb, the operator's own command, a personal instance's own login) sends through
``MergeRequestApproval``; any other string naming the approve endpoint is refused unless it sends no approval.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/backends/gitlab/merge_request_approval.py"
NON_SENDERS = {
    ("teatree/utils/forge_write_routes.py", "{mr}/approve"): "the write guard's route pattern recognises an approval",
    ("teatree/forge_writer/urls.py", "v1/approve"): "the writer's own URL receives an order and builds no endpoint",
}
APPROVERS = (
    "teatree/forge_writer/owner_verbs.py",
    "teatree/cli/review/post_impl.py",
    "teatree/forge_client/gitlab_merge_request.py",
)
_SENDER_CLASS = "MergeRequestApproval"


def _text(node: ast.AST) -> str:
    """The literal text of a string or f-string, its placeholders left out."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    return ""


def _strings(tree: ast.AST) -> list[ast.expr]:
    """Every string and f-string in source order, an f-string's own literal parts left out so it counts once."""
    parts = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
    strings = [
        node for node in ast.walk(tree) if isinstance(node, (ast.Constant, ast.JoinedStr)) and id(node) not in parts
    ]
    return sorted(strings, key=lambda node: (node.lineno, node.col_offset))


def _names_the_approve_endpoint(text: str) -> bool:
    return text.split("?", 1)[0].rstrip("/$").endswith("/approve")


def _approve_endpoints(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == HOME:
            continue
        found += [
            f"{relative}:{node.lineno}"
            for node in _strings(parsed_file(path))
            if _names_the_approve_endpoint(text := _text(node)) and (relative, text) not in NON_SENDERS
        ]
    return found


def _builds_the_sender(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == _SENDER_CLASS
        for node in ast.walk(tree)
    )


def test_no_module_but_the_sender_builds_an_approval_endpoint() -> None:
    assert _approve_endpoints(SRC) == []


def test_each_non_sender_still_names_the_endpoint_it_is_allowed_for() -> None:
    named = {(relative, _text(node)) for relative, _ in NON_SENDERS for node in _strings(parsed_file(SRC / relative))}

    assert set(NON_SENDERS) <= named


def test_each_way_of_approving_sends_through_the_one_sender() -> None:
    assert [relative for relative in APPROVERS if not _builds_the_sender(parsed_file(SRC / relative))] == []


def test_the_scan_sees_a_second_sender(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'a = f"projects/{p}/merge_requests/{iid}/approve"\n'
        'b = "projects/1/merge_requests/2/approve"\n'
        'c = f"projects/{p}/merge_requests/{iid}/unapprove"\n'
        'd = f"projects/{p}/merge_requests/{iid}/approvals"\n'
        'e = "approve"\n',
        encoding="utf-8",
    )

    assert _approve_endpoints(tmp_path) == ["second.py:1", "second.py:2"]


def test_the_scan_sees_an_approval_endpoint_built_on_any_base(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'a = f"{base}/approve"\nb = base + "/approve/"\nc = f"{base}/approve?sha={sha}"\n', encoding="utf-8"
    )

    assert _approve_endpoints(tmp_path) == ["second.py:1", "second.py:2", "second.py:3"]


def test_the_writer_posting_its_own_approval_is_seen(tmp_path: Path) -> None:
    writer = tmp_path / "teatree" / "forge_writer" / "owner_verbs.py"
    writer.parent.mkdir(parents=True)
    mutated = (SRC / "teatree" / "forge_writer" / "owner_verbs.py").read_text(encoding="utf-8") + (
        "\n\ndef _approve_directly(sender, admitted, base):\n"
        '    return sender.send(admitted, "POST", f"{base}/approve", {})\n'
    )
    writer.write_text(mutated, encoding="utf-8")

    assert _approve_endpoints(tmp_path) == [f"teatree/forge_writer/owner_verbs.py:{len(mutated.splitlines())}"]


def test_an_allowed_string_in_another_module_is_still_seen(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text('route = "{mr}/approve"\n', encoding="utf-8")

    assert _approve_endpoints(tmp_path) == ["second.py:1"]
