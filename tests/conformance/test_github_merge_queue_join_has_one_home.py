"""The GitHub merge queue join is one document, sent by the factory's merge through the write guard and by the writer.

The forge writer sends a person's join behind its own head gates, as it sends a train join.
"""

import ast

from teatree.forge_writes.routes import GITHUB, GRAPHQL_MUTATIONS
from teatree.utils.github_merge_queue import JOIN
from teatree.utils.graphql_document import single_mutation
from tests.conformance._src_tree import every_src_module

_HOME = "teatree/utils/github_merge_queue.py"
_SENDER = "teatree/backends/github/merge_queue.py"
_GUARD = "teatree/forge_writes/guard.py"
_PERSON_WRITER = "teatree/forge_writer/owner_verbs.py"
_ROOT = "enqueuePullRequest"


def _spells_the_mutation(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and _ROOT in node.value
        for node in ast.walk(tree)
    )


def _reads_the_document(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.alias) and node.name == "JOIN" for node in ast.walk(tree))


def test_the_join_is_the_one_enqueue_mutation_bound_to_a_head() -> None:
    assert single_mutation(JOIN)[0] == _ROOT
    assert "$expectedHeadOid" in JOIN
    assert "jump" not in JOIN


def test_only_the_home_spells_the_mutation() -> None:
    spelled = {path for path, tree in every_src_module() if _spells_the_mutation(tree)}

    assert spelled == {_HOME}


def test_only_the_sender_and_the_guard_read_the_document() -> None:
    readers = {path for path, tree in every_src_module() if _reads_the_document(tree)}

    assert readers == {_SENDER, _GUARD}


def _builds_the_join(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Attribute) and node.attr == "join_document" for node in ast.walk(tree))


def test_only_the_factory_merge_and_the_person_writer_build_the_join() -> None:
    builders = {path for path, tree in every_src_module() if _builds_the_join(tree)}

    assert builders == {_SENDER, _PERSON_WRITER}


def test_the_join_is_not_a_mutation_any_write_may_carry() -> None:
    assert _ROOT not in GRAPHQL_MUTATIONS[GITHUB]


def test_a_second_spelling_is_seen() -> None:
    assert _spells_the_mutation(ast.parse('QUERY = "mutation { enqueuePullRequest(input: {}) { clientMutationId } }"'))
