"""The reason a ``tasks`` command was given: inline (standard input already read for ``-``) or in a file."""

import pathlib


def resolve_reason(*, reason: str, reason_file: pathlib.Path | None) -> str:
    if reason:
        return reason
    if reason_file is not None:
        return reason_file.read_text()
    return ""
