import ast
from inspect import getsource

from teatree.core.cleanup import artifact_removal, artifact_sizing, disk_usage
from teatree.core.retention import run_scratch_sweep, scratch, scratch_tree
from teatree.loop import done_worktree_slice, mechanical_resources


def test_reclaim_readers_share_the_file_allocation_rule() -> None:
    readers = (
        disk_usage,
        artifact_sizing,
        artifact_removal,
        done_worktree_slice,
        mechanical_resources,
        scratch_tree,
        run_scratch_sweep,
        scratch,
    )
    stat_readers = [
        module
        for module in readers
        for node in ast.walk(ast.parse(getsource(module)))
        if isinstance(node, ast.Attribute) and node.attr in {"st_blocks", "st_size"}
    ]
    assert stat_readers == [disk_usage]
