"""One module decides what an admin's ``factory:`` words mean; no other source spells the prefix as a rule."""

import re
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

SRC = Path(teatree.__file__).resolve().parent
HOME = SRC / "core" / "intake" / "standing_rule_words.py"
#: A regex for the prefix, the bare prefix as a string literal, or a ``startswith`` on it: code that decides it.
DECIDES_THE_PREFIX = re.compile(r"factory\\s\*\\?:|[\"']factory:[\"']|startswith\(\s*[\"']factory:", re.IGNORECASE)


def deciding_modules(root: Path) -> list[Path]:
    return sorted(path for path in python_files(root) if DECIDES_THE_PREFIX.search(path.read_text(encoding="utf-8")))


def test_only_the_standing_rule_words_module_decides_the_factory_prefix() -> None:
    assert deciding_modules(SRC) == [HOME]


def test_a_second_decider_is_found(tmp_path: Path) -> None:
    (tmp_path / "elsewhere.py").write_text('RULE = re.compile(r"\\A\\s*factory\\s*:")\n', encoding="utf-8")
    (tmp_path / "prose.py").write_text('"""What colleagues see of the factory: nothing."""\n', encoding="utf-8")
    (tmp_path / "literal.py").write_text('if words.startswith("factory:"):\n    pass\n', encoding="utf-8")

    assert [path.name for path in deciding_modules(tmp_path)] == ["elsewhere.py", "literal.py"]
