"""The hand-over's credential, write purpose, remote URL and box label each have one home; nothing else spells them."""

import ast
from collections.abc import Callable, Iterable
from pathlib import Path

from tests._factory_owned import instance_sources

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"

_CREDENTIAL_HOME = {"forge_client/gitlab_issues.py"}
_PURPOSE_HOME = {"forge_writes/guard.py"}
_REMOTE_HOME = {"utils/git_remote.py"}
_BOX_LABEL_HOME = {"ticket_intake/factory_instance.py"}
_LOOKUP = "get_gitlab_token_for_remote"
_NO_CREDENTIAL_TEXT = "no authoring credential resolves"


def _looks_up_the_authoring_credential(tree: ast.AST) -> bool:
    return any(
        (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == _LOOKUP)
        or (isinstance(node, ast.Constant) and isinstance(node.value, str) and _NO_CREDENTIAL_TEXT in node.value)
        for node in ast.walk(tree)
    )


def _spells_the_presence_purpose(tree: ast.AST) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == "presence" for node in ast.walk(tree))


def _builds_a_gitlab_remote(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.JoinedStr)
        and len(node.values) > 1
        and isinstance(first := node.values[0], ast.Constant)
        and str(first.value).startswith("https://gitlab.com/")
        and isinstance(last := node.values[-1], ast.Constant)
        and str(last.value).endswith(".git")
        for node in ast.walk(tree)
    )


def _is_scope(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "LABEL_SCOPE"


def _builds_a_box_label(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = node.values
            if any(
                isinstance(part, ast.FormattedValue)
                and _is_scope(part.value)
                and index + 1 < len(parts)
                and isinstance(parts[index + 1], ast.FormattedValue)
                for index, part in enumerate(parts)
            ):
                return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _is_scope(node.left):
            return True
    return False


def _spellers(paths: Iterable[Path], spells: Callable[[ast.AST], bool]) -> set[str]:
    return {path.relative_to(SRC).as_posix() for path in paths if spells(ast.parse(path.read_text(encoding="utf-8")))}


def test_only_the_authoring_home_looks_up_the_bot_credential_or_words_its_absence() -> None:
    assert _spellers(instance_sources(), _looks_up_the_authoring_credential) == _CREDENTIAL_HOME


def test_only_the_guard_spells_the_presence_purpose() -> None:
    assert _spellers(SRC.rglob("*.py"), _spells_the_presence_purpose) == _PURPOSE_HOME


def test_only_the_remote_helper_builds_a_gitlab_remote_url() -> None:
    assert _spellers(SRC.rglob("*.py"), _builds_a_gitlab_remote) == _REMOTE_HOME


def test_only_the_box_label_helper_joins_the_scope_to_a_name() -> None:
    assert _spellers(SRC.rglob("*.py"), _builds_a_box_label) == _BOX_LABEL_HOME


def test_the_checks_see_each_spelling_and_pass_the_look_alikes() -> None:
    def seen(check: Callable[[ast.AST], bool], source: str) -> bool:
        return check(ast.parse(source))

    assert seen(_looks_up_the_authoring_credential, "config.get_gitlab_token_for_remote(remote)")
    assert seen(_looks_up_the_authoring_credential, "msg = 'x: no authoring credential resolves (y)'")
    assert not seen(_looks_up_the_authoring_credential, "def get_gitlab_token_for_remote(self, remote): ...")
    assert seen(_spells_the_presence_purpose, "GitLabIssues(token=t, purpose='presence')")
    assert not seen(_spells_the_presence_purpose, "kind = 'factory-presence'")
    assert seen(_builds_a_gitlab_remote, "remote = f'https://gitlab.com/{project}.git'")
    assert not seen(_builds_a_gitlab_remote, "link = f'https://gitlab.com/{project}/-/issues/{iid}'")
    assert seen(_builds_a_box_label, "label = f'{LABEL_SCOPE}{name}'")
    assert seen(_builds_a_box_label, "label = LABEL_SCOPE + name")
    assert not seen(_builds_a_box_label, "park = f'{LABEL_SCOPE}parked'")
    assert not seen(_builds_a_box_label, "why = f'carries no {LABEL_SCOPE} label, which {owner!r} owns'")
