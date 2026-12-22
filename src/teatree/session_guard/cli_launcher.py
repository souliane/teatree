import re
from pathlib import PurePath

MANAGE_SCRIPT = "manage.py"
LAUNCHER_PROGRAMS = frozenset({MANAGE_SCRIPT, "django-admin"})
LAUNCHER_MODULES = frozenset({"teatree", "django"})
PYTHON_PROGRAM = re.compile(r"python(?:\d+(?:\.\d+)*)?")
_VALUE_OPTIONS = frozenset({"-X", "-W"})


def t3_tokens(tokens: list[str]) -> list[str]:
    launcher = _launcher_length(tokens)
    return ["t3", *tokens[launcher:]] if launcher else tokens


def _launcher_length(tokens: list[str]) -> int:
    name = PurePath(tokens[0]).name if tokens else ""
    if name in LAUNCHER_PROGRAMS:
        return 1
    return _python_launcher_length(tokens) if PYTHON_PROGRAM.fullmatch(name) else 0


def _python_launcher_length(tokens: list[str]) -> int:
    options = enumerate(tokens[1:], start=1)
    for index, option in options:
        if option in _VALUE_OPTIONS:
            next(options, None)
        elif option == "-m":
            _, module = next(options, (0, ""))
            return index + 2 if module in LAUNCHER_MODULES else 0
        elif option[:2] == "-m":
            return index + 1 if option[2:] in LAUNCHER_MODULES else 0
        elif option[:2] == "-c":
            return 0
        elif not option.startswith("-"):
            return index + 1 if PurePath(option).name == MANAGE_SCRIPT else 0
    return 0
