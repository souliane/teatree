"""The proof reads the repository, the remote, the forge and the rows; nothing in it may name one of them."""

import ast
import re
from pathlib import Path

import pytest

from teatree import cleanup_proof

PACKAGE = Path(cleanup_proof.__file__).parent
_ABSOLUTE_OR_HOME = re.compile(r"^(?:/[\w.]|~/|[A-Za-z]:\\)|/(?:home|Users)/")
_WORKSPACE_PATH = re.compile(r"workspace[/\\]|[/\\]workspace|t3-workspaces")
_CONCRETE_REF = re.compile(
    r"^(?:origin/|refs/(?:heads|remotes|tags)/)?(?:main|master|develop|development|release|trunk)$"
)
_NAMED_REF = re.compile(r"^(?:refs/(?:heads|remotes|tags)/|origin/)[^/{}\s]+")
_TICKET_ID = re.compile(r"(?<![\w&])#\d+\b|\b(?i:issue)[ -]?\d+\b|\b[A-Z]{2,}-\d+\b")


def _string_violations(text: str) -> list[str]:
    found = []
    if _ABSOLUTE_OR_HOME.search(text) or _WORKSPACE_PATH.search(text):
        found.append(f"a path: {text!r}")
    if _CONCRETE_REF.match(text.strip()) or _NAMED_REF.match(text.strip()):
        found.append(f"a branch or ref: {text!r}")
    return found


def _collection_violations(tree: ast.Module) -> list[str]:
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
            continue
        values = (
            [*node.value.keys, *node.value.values]
            if isinstance(node.value, ast.Dict)
            else node.value.elts
            if isinstance(node.value, ast.Tuple | ast.List | ast.Set)
            else []
        )
        if values and all(isinstance(value, ast.Constant) and isinstance(value.value, str) for value in values):
            found.append(f"a collection of string literals on line {node.lineno}")
    return found


def violations_in_module(source: str) -> list[str]:
    tree = ast.parse(source)
    found = _collection_violations(tree)
    found += [
        message
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for message in _string_violations(node.value)
    ]
    found += [f"a ticket or issue id: {match.group()!r}" for match in _TICKET_ID.finditer(source)]
    return found


class TestTheGuardCanFail:
    @pytest.mark.parametrize(
        ("source", "kind"),
        [
            pytest.param('PROTECTED = ("keep-me", "and-me")\n', "collection", id="an-allow-list"),
            pytest.param('KEEP = {"a": "b"}\n', "collection", id="a-mapping"),
            pytest.param(
                'def f():\n    keep = {"keep-me", "and-me"}\n    return keep\n',
                "collection",
                id="a-local-allow-list",
            ),
            pytest.param('ROOT = "/home/someone/code"\n', "path", id="a-home-path"),
            pytest.param('ROOT = "/srv/data"\n', "path", id="an-absolute-path"),
            pytest.param('ROOT = "~/code"\n', "path", id="a-tilde-path"),
            pytest.param('ROOT = "build/workspace/repo"\n', "path", id="a-workspace-path"),
            pytest.param('DEFAULT = "main"\n', "branch", id="a-branch-name"),
            pytest.param('DEFAULT = "origin/main"\n', "branch", id="a-remote-branch"),
            pytest.param('REF = "refs/heads/release-1"\n', "branch", id="a-concrete-ref"),
            pytest.param("# kept for #412\n", "id", id="a-ticket-number"),
            pytest.param("# see PROJ-123\n", "id", id="a-tracker-key"),
        ],
    )
    def test_each_forbidden_shape_is_found(self, source: str, kind: str) -> None:
        assert any(kind in message for message in violations_in_module(source))

    def test_what_a_judgment_is_built_from_is_not_flagged(self) -> None:
        source = 'def f(branch):\n    return [f"refs/heads/{branch}", "--heads", "refs/remotes/"]\n__all__ = ["f"]\n'

        assert violations_in_module(source) == []


class TestTheProofNamesNothing:
    @pytest.mark.parametrize("module", sorted(PACKAGE.glob("*.py")), ids=lambda path: path.name)
    def test_no_module_names_a_branch_a_path_a_ticket_or_a_list(self, module: Path) -> None:
        assert violations_in_module(module.read_text(encoding="utf-8")) == []

    def test_the_package_has_the_modules_the_proof_is_built_from(self) -> None:
        assert {path.stem for path in PACKAGE.glob("*.py")} >= {"live_remote", "working_files", "removal_verdict"}
