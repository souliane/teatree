import re
from collections.abc import Iterator

from teatree.session_guard.destination_proof import prefix_inert
from teatree.session_guard.shell_argv import Argv

READ_METHODS = frozenset({"GET", "HEAD"})
READ_HEADERS = frozenset(
    {"accept", "authorization", "private-token", "job-token", "metadata-flavor", "host", "user-agent"}
)
CURL_READ_FLAGS = frozenset(
    [
        "-s",
        "--silent",
        "-S",
        "--show-error",
        "-f",
        "--fail",
        "--fail-with-body",
        "-L",
        "--location",
        "-v",
        "--verbose",
        "-i",
        "--include",
        "-I",
        "--head",
        "-4",
        "--ipv4",
        "-6",
        "--ipv6",
        "--compressed",
        "--version",
    ]
)
CURL_READ_VALUE_OPTIONS = frozenset(
    [
        "-o",
        "--output",
        "-w",
        "--write-out",
        "-m",
        "--max-time",
        "--connect-timeout",
        "--retry",
        "-H",
        "--header",
        "-D",
        "--dump-header",
        "-A",
        "--user-agent",
        "--url",
        "-X",
        "--request",
    ]
)
WGET_READ_FLAGS = frozenset(
    ["-q", "--quiet", "-S", "--server-response", "--spider", "-nv", "--no-verbose", "--version"]
)
WGET_READ_VALUE_OPTIONS = frozenset(["-O", "--output-document", "-T", "--timeout", "--header", "--method"])
METHOD_OPTIONS = frozenset({"-X", "--request", "--method"})
HEADER_OPTIONS = frozenset({"-H", "--header"})


def _read_value(option: str, value: str) -> bool:
    if any(char in value for char in "$`"):
        return False
    if option in METHOD_OPTIONS:
        return value.upper() in READ_METHODS
    if option in HEADER_OPTIONS:
        return value.partition(":")[0].lower() in READ_HEADERS
    literal = re.sub(r"%\{[A-Za-z_]+\}", "", value) if option in {"-w", "--write-out"} else value
    return not any(char in literal for char in "{}*?[")


def _read_url(value: str) -> bool:
    if any(char in value for char in "$`"):
        return False
    return (
        value.partition("://")[0].lower() in {"http", "https"}
        if "://" in value
        else not any(char in value for char in "{}*?[")
    )


def _options(tokens: list[str], *, wget: bool) -> Iterator[tuple[str, str]]:
    flags, values = (WGET_READ_FLAGS, WGET_READ_VALUE_OPTIONS) if wget else (CURL_READ_FLAGS, CURL_READ_VALUE_OPTIONS)
    remaining = iter(tokens)
    positional = False
    for argument in remaining:
        if positional or not argument.startswith("-"):
            yield "--url", argument
        elif argument == "--":
            positional = True
        elif argument in flags:
            yield argument, ""
        elif argument.startswith("--"):
            option, equals, value = argument.partition("=")
            if equals and not wget:
                yield argument, ""
            elif option in values:
                yield option, value if equals else next(remaining, "")
            else:
                yield argument, ""
        else:
            letters = iter(enumerate(argument[1:], start=1))
            for index, letter in letters:
                option = f"-{letter}"
                if option in values:
                    yield option, argument[index + 1 :] or next(remaining, "")
                    break
                yield option, ""


def proves_http_read(argv: Argv) -> bool:
    if not prefix_inert(argv.prefix):
        return False
    wget = argv.program == "wget"
    flags, values = (WGET_READ_FLAGS, WGET_READ_VALUE_OPTIONS) if wget else (CURL_READ_FLAGS, CURL_READ_VALUE_OPTIONS)
    for option, value in _options(argv.tokens[1:], wget=wget):
        if option == "--url":
            if not value or not _read_url(value):
                return False
        elif option in flags:
            continue
        elif option not in values or not value or not _read_value(option, value):
            return False
    return True
