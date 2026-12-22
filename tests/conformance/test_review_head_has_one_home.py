"""The head a reviewer ticket's review is aimed at (``extra["reviewed_sha"]``) is written in one module.

Recording it anywhere but beside the review task lets a scanner run whose signals are dropped mark the head
reviewed with no task, and the pull request is then never reviewed.
"""

import ast
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from tests._factory_owned import is_factory_owned
from tests.conformance._extra_walk import string_constants, writer_keys
from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, iter_parsed_modules, python_files, src_modules

SRC = REPO_ROOT / "src"
HOME = "teatree/core/models/ticket_evidence.py"
SAME_NAME_ELSEWHERE = {
    "teatree/agents/attempt_recorder.py": 1,  # a verdict envelope, not a ticket's extra
    "teatree/core/management/commands/_review_impl.py": 1,  # a status report payload
}
_KEY = "reviewed_sha"


def _writers(modules: Iterable[tuple[Path, ast.Module]], root: Path) -> Counter[str]:
    return +Counter(
        {
            str(path.relative_to(root)): sum(key == _KEY for _, key in writer_keys(tree, string_constants(tree)))
            for path, tree in modules
        }
    )


def _whole_src() -> list[tuple[Path, ast.Module]]:
    beside_core = [path for path in python_files(SRC) if is_factory_owned(path) or not path.is_relative_to(SRC_DIR)]
    return [*src_modules(), *((path, ast.parse(path.read_text(encoding="utf-8"))) for path in beside_core)]


def test_only_the_home_records_a_review_head() -> None:
    writers = _writers(_whole_src(), SRC)

    assert set(writers) - set(SAME_NAME_ELSEWHERE) == {HOME}
    assert {path: writers[path] for path in SAME_NAME_ELSEWHERE} == SAME_NAME_ELSEWHERE


def test_the_walk_sees_every_shape_a_second_writer_takes(tmp_path: Path) -> None:
    shapes = {
        "merge.py": 'ticket.merge_extra(set_keys={"reviewed_sha": head})\n',
        "subscript.py": 'set_keys = {}\nset_keys["reviewed_sha"] = head\n',
        "seed.py": 'Ticket.objects.get_or_create(defaults={"extra": {"reviewed_sha": head} if head else {}})\n',
        "helper.py": 'get_or_create_ticket(url, extra={"reviewed_sha": head})\n',
    }
    for name, source in shapes.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    found = _writers(iter_parsed_modules(tmp_path), tmp_path)

    assert set(found) == set(shapes)
