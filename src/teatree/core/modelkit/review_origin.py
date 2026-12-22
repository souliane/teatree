"""The class a reviewer ticket is recorded under: our own merge request, or one of three colleague kinds."""

#: The key the review admission records a reviewer ticket's class under.
ORIGIN_KEY = "review_origin"
MANUAL = "manual"
DIRECT = "direct"
AUTOMATIC = "automatic"
OWN = "own"
COLLEAGUE_ORIGINS = frozenset({AUTOMATIC, MANUAL, DIRECT})


#: The classes whose review starts with no author ticket: our own merge request, or a colleague's request.
STARTS_WITHOUT_AUTHOR_TICKET = frozenset({OWN, *COLLEAGUE_ORIGINS})


def classed_as_colleague_request(extra: object) -> bool:
    return isinstance(extra, dict) and extra.get(ORIGIN_KEY) in COLLEAGUE_ORIGINS


def classed_to_start_without_author(extra: object) -> bool:
    return isinstance(extra, dict) and extra.get(ORIGIN_KEY) in STARTS_WITHOUT_AUTHOR_TICKET


def classed_as_own_request(extra: object) -> bool:
    return isinstance(extra, dict) and extra.get(ORIGIN_KEY) == OWN
