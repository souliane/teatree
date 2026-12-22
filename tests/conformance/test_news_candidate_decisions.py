"""The news candidate card marker is defined once, on its durable owner."""

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files, spells


def test_the_article_model_owns_the_marker_and_both_ends_use_it() -> None:
    root = REPO_ROOT / "src"
    marker = "news-candidate:"
    owners = {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if marker in path.read_text(encoding="utf-8") and spells(parsed_file(path), marker)
    }
    assert owners == {"teatree/core/models/pending_article_suggestion.py"}
