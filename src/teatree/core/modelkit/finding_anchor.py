"""Where a review finding points: ``file:line``, the file alone when no line is known, else nothing."""


def is_line_anchored(file: str, line: int) -> bool:
    return bool(file) and line > 0


def finding_anchor(file: str, line: int) -> str:
    return f"{file}:{line}" if is_line_anchored(file, line) else file
