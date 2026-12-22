"""The forge events that are never stored: each only brings the loops reading its request forward."""

from collections.abc import Mapping

type Kind = tuple[str, str]

NEVER_STORED: Mapping[Kind, str] = {
    ("github", "check_suite"): "a CI status decides nothing itself: the merge sweep reads the live verdict",
    ("gitlab", "pipeline"): "a CI status decides nothing itself: the merge sweep reads the live verdict",
}


def is_never_stored(source: str, event_name: str) -> bool:
    return (source, event_name) in NEVER_STORED
