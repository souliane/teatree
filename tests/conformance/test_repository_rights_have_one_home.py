import ast

import pytest

from tests.conformance._src_tree import REPO_ROOT, every_src_module

HOME = "teatree/config/repos_row.py"
_RAW_REPOSITORY_FIELDS = frozenset({"repo_actions", "_repo_actions", "review_team"})
_REVIEW_METADATA_READERS = {
    "teatree/core/review/mr_triage.py": {"facts.repo_owner"},
    "teatree/loop/scanners/review_nag.py": {"self.repo_owner"},
    "teatree/seam_default/repos.py": {"repo.review_team", "spec.owner"},
}
RETIRED_NAMES = frozenset({"factory_own", "factory_own_paths", "factory_own_project_paths", "colleague_ci_files"})
RETIRED_PREDICATES = frozenset(
    {"is_factory_own_repo", "unrequested_review_repo_slugs", "unlisted_review_owner", "unlisted_repo_owner"}
)


_OTHER_ACTIONS_READERS = {
    "teatree/agents/coordinator_answer_contract.py": {"result.get('actions')"},
    "teatree/agents/reactive_envelope_recorders.py": {"result.get('actions')"},
    "teatree/core/modelkit/card_subject.py": {"evidence['colleague']", "raw.get('colleague')"},
    "teatree/core/publishing/slack_blocks.py": {"payload.get('actions')"},
    "teatree/forge_identity/agreements.py": {"raw.get('actions')"},
    "teatree/forge_writer/owner_request.py": {"given.get('colleague')"},
    "teatree/loop/question_tap.py": {"payload.get('actions')"},
}


def _reads_owner(node: ast.AST) -> bool:
    match node:
        case ast.Attribute(attr="owner" | "repo_owner"):
            return True
        case ast.Subscript(slice=ast.Constant(value="owner")):
            return True
        case ast.Call(func=ast.Attribute(attr="get"), args=[ast.Constant(value="owner"), *_]):
            return True
        case _:
            return False


def _names_review_team(node: ast.AST) -> bool:
    match node:
        case ast.Constant(value="engineering" | "devops" | "unlisted"):
            return True
        case ast.Attribute(value=ast.Name(id="RepoOwner")):
            return True
        case _:
            return False


def _ownership_reads(nodes: tuple[ast.AST, ...], path: str) -> set[str]:
    if not any(map(_names_review_team, nodes)):
        return set()
    allowed = _REVIEW_METADATA_READERS.get(path, set())
    return {ast.unparse(node) for node in nodes if _reads_owner(node)} - allowed


def _alternate_rights(tree: ast.Module, path: str = "") -> set[str]:
    nodes = tuple(ast.walk(tree))
    found = _ownership_reads(nodes, path)
    for node in nodes:
        match node:
            case ast.Attribute(attr=name) if name in RETIRED_NAMES | _RAW_REPOSITORY_FIELDS:
                if ast.unparse(node) not in _REVIEW_METADATA_READERS.get(path, set()):
                    found.add(name)
            case ast.Attribute(value=ast.Name(id="repo" | "repository"), attr="colleague" as name):
                found.add(name)
            case (
                ast.Call(func=ast.Attribute(attr="get"), args=[ast.Constant(value="actions" | "colleague"), *_])
                | ast.Subscript(slice=ast.Constant(value="actions" | "colleague"))
            ):
                if (expression := ast.unparse(node)) not in _OTHER_ACTIONS_READERS.get(path, set()):
                    found.add(expression)
            case ast.Constant(value=str() as name) if name in RETIRED_NAMES | _RAW_REPOSITORY_FIELDS:
                found.add(name)
            case ast.FunctionDef(name=name) if name in RETIRED_PREDICATES:
                found.add(name)
            case ast.ClassDef(name="RepoAction"):
                found.add("RepoAction")
    return found


def test_repository_rights_have_one_home() -> None:
    assert {
        path: names for path, tree in every_src_module() if path != HOME and (names := _alternate_rights(tree, path))
    } == {}


@pytest.mark.parametrize(
    "reader",
    [
        "repo.repo_actions",
        'getattr(repo, "repo_actions")',
        'key = "repo_actions"\nrights = getattr(target, key)',
        'def independently_reviewable(candidate):\n    team = candidate.owner\n    return team == "engineering"',
        "check = RepoOwner.DEVOPS\nteam = repository.repo_owner\npermitted = team != check",
        'team = row.get("owner")\npermitted = team == "engineering"',
        "repo.colleague",
        'repository.get("actions")',
        'row["actions"]',
        'def independently_reviewable(candidate): return candidate.owner == "engineering"',
        "repo.factory_own",
        "repos.colleague_ci_files",
        'repo.get("factory_own")',
        "def is_factory_own_repo(repo): pass",
        "class RepoAction: pass",
    ],
)
def test_a_second_rights_reader_is_seen(reader: str) -> None:
    assert _alternate_rights(ast.parse(reader))


def test_issue_sweep_docs_name_the_action() -> None:
    blueprint = (REPO_ROOT / "docs/BLUEPRINT.md").read_text()
    sweep = (REPO_ROOT / "skills/sweeping-tickets/SKILL.md").read_text()
    assert "teatree.config.repos_row.sweep_paths" not in blueprint
    assert "factory_repo" not in sweep
    assert "sweep_issues" in sweep
