"""A ticket's recorded forge merge is read only through ``ForgeMerge.recorded``, so its readers agree on its commit."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/core/merge/forge_merge_record.py"
_RECORD = "forge_merge_evidence"


def _reads_the_record(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == _RECORD:
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "teatree.core.merge.forge_merge_record"
            and any(alias.name == "EVIDENCE_KEY" for alias in node.names)
        ):
            return True
    return False


def test_only_the_home_reads_the_recorded_forge_merge() -> None:
    readers = {name for name, tree in every_src_module() if _reads_the_record(tree)}

    assert readers == {HOME}, "the recorded forge merge is read beside ForgeMerge.recorded"


def test_a_planted_second_reader_of_the_record_is_caught() -> None:
    by_key = ast.parse('def landed(ticket):\n    return ticket.extra["forge_merge_evidence"]["merged_sha"]\n')
    by_import = ast.parse("from teatree.core.merge.forge_merge_record import EVIDENCE_KEY\n")

    assert _reads_the_record(by_key)
    assert _reads_the_record(by_import)
