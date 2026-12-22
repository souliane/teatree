"""The request chain of a machine-facing process is spelled once, in ``teatree.utils.django_bootstrap``.

The project settings carry the browser chain; every other settings module and every test that serves a
machine-facing process reads ``SESSIONLESS_MIDDLEWARE``, so the processes and their tests cannot drift apart.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, python_files

HOME = "src/teatree/utils/django_bootstrap.py"
PROJECT_SETTINGS = "src/teatree/settings.py"
SECURITY_MIDDLEWARE = "django.middleware.security.SecurityMiddleware"


def _spells_a_middleware_list(source: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.List | ast.Tuple)
        and SECURITY_MIDDLEWARE in {element.value for element in node.elts if isinstance(element, ast.Constant)}
    ]


def _spellings(repo: Path) -> dict[str, list[int]]:
    found = {}
    for path in sorted([*python_files(repo / "src"), *python_files(repo / "tests")]):
        relative = path.relative_to(repo).as_posix()
        source = path.read_text(encoding="utf-8")
        if relative in {HOME, PROJECT_SETTINGS} or SECURITY_MIDDLEWARE not in source:
            continue
        if lines := _spells_a_middleware_list(source):
            found[relative] = lines
    return found


def test_no_module_but_the_home_spells_the_sessionless_request_chain() -> None:
    assert _spellings(REPO_ROOT) == {}


def test_a_spelled_chain_is_seen_and_a_single_name_is_not(tmp_path: Path) -> None:
    for name, source in {
        "src/settings.py": f'MIDDLEWARE = ["{SECURITY_MIDDLEWARE}"]\n',
        "tests/kit.py": f'CHAIN = ("{SECURITY_MIDDLEWARE}", "x.Middleware")\n',
        "tests/headers.py": f'HEADERS = "{SECURITY_MIDDLEWARE}"\n',
        "tests/through_the_home.py": "MIDDLEWARE = list(SESSIONLESS_MIDDLEWARE)\n",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(source, encoding="utf-8")

    assert set(_spellings(tmp_path)) == {"src/settings.py", "tests/kit.py"}
