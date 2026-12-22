"""Validate and compare Git commit identifiers."""

import re

MIN_ABBREVIATED_SHA_LEN = 7

_FULL_GIT_SHA = re.compile(r"[0-9a-f]{40}")
_HEX_PREFIX = re.compile(rf"[0-9a-f]{{{MIN_ABBREVIATED_SHA_LEN},64}}")


def is_full_git_sha(value: str) -> bool:
    return _FULL_GIT_SHA.fullmatch(value) is not None


def same_commit(left: str, right: str) -> bool:
    shorter, longer = sorted((left.strip().lower(), right.strip().lower()), key=len)
    if _HEX_PREFIX.fullmatch(shorter) is None or _HEX_PREFIX.fullmatch(longer) is None:
        return False
    return longer.startswith(shorter)


def is_commit_prefix(prefix: str, head: str) -> bool:
    return len(prefix.strip()) <= len(head.strip()) and same_commit(prefix, head)
