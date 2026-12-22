"""The login of the account running a process is read in ``utils/os_login.py`` and nowhere else in ``src/``."""

import ast

from tests.conformance._src_tree import REPO_ROOT, python_files

SRC = REPO_ROOT / "src"
HOME = "teatree/utils/os_login.py"
_LOGIN_READS = {"getuser", "getlogin", "pw_name"}


def _reads_the_login(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Attribute) and node.attr in _LOGIN_READS)
        or (isinstance(node, ast.ImportFrom) and any(alias.name in _LOGIN_READS for alias in node.names))
        for node in ast.walk(tree)
    )


def _login_readers(sources: dict[str, str]) -> set[str]:
    return {relative for relative, source in sources.items() if _reads_the_login(ast.parse(source))}


def test_only_the_home_reads_the_acting_login() -> None:
    sources = {str(path.relative_to(SRC)): path.read_text(encoding="utf-8") for path in python_files(SRC)}

    assert _login_readers(sources) == {HOME}


def test_the_scan_sees_every_spelling_of_a_second_reader_and_spares_other_account_lookups() -> None:
    planted = {
        "a.py": "import getpass\ngetpass.getuser()\n",
        "b.py": "from getpass import getuser\n",
        "c.py": "import os\nos.getlogin()\n",
        "d.py": "import os, pwd\npwd.getpwuid(os.getuid()).pw_name\n",
        "home_dir.py": "import os, pwd\npwd.getpwuid(os.geteuid()).pw_dir\n",
        "password_prompt.py": "import getpass\ngetpass.getpass('token: ')\n",
        "uid_by_name.py": "import pwd\npwd.getpwnam('worker').pw_uid\n",
    }

    assert _login_readers(planted) == {"a.py", "b.py", "c.py", "d.py"}
