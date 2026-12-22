"""A token's fingerprint: the first eight hex digits of its sha256, enough to recognise it and useless to use."""

import hashlib

_LENGTH = 8


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:_LENGTH]
