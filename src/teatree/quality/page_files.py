"""The page files of a package, its templates and static files, and the tests that render them."""

_PACKAGES = "src/teatree/"
_FOLDERS = frozenset({"templates", "static"})


def page_file_tests(path: str) -> str | None:
    """The test folder of the package whose template or static file *path* is; ``None`` for any other path."""
    package, _, inside = path.removeprefix(_PACKAGES).partition("/")
    if not path.startswith(_PACKAGES) or path.endswith(".py") or inside.partition("/")[0] not in _FOLDERS:
        return None
    return f"tests/teatree_{package}"
