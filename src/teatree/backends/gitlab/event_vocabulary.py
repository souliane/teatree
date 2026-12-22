from collections.abc import Iterator, Mapping

type Pair = tuple[str, str]

HOOK_FLAG_BY_FAMILY: Mapping[str, str] = {
    "merge_request": "merge_requests_events",
    "note": "note_events",
    "pipeline": "pipeline_events",
    "push": "push_events",
    "issue": "issues_events",
}

SUBSCRIBED: Mapping[str, tuple[str, ...]] = {
    "merge_request": ("open", "close", "reopen", "update", "approved", "unapproved", "approval", "unapproval", "merge"),
    "pipeline": (
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "success",
        "failed",
        "canceled",
        "skipped",
        "manual",
        "scheduled",
    ),
    "note": ("", "create", "update"),
    "issue": ("open", "close", "reopen", "update"),
    "push": ("",),
}

SETTLED_WITHOUT_REACTION: Mapping[Pair, str] = {
    ("pipeline", "waiting_for_resource"): "no job has started, so there is no verdict to act on",
    ("pipeline", "preparing"): "no job has started, so there is no verdict to act on",
    ("pipeline", "scheduled"): "no job has started, so there is no verdict to act on",
    ("pipeline", "manual"): "it waits for a person to start a job; the change that follows arrives as its own event",
    ("pipeline", "skipped"): "no job ran, so there is no verdict to act on",
}


def subscribed_pairs() -> Iterator[Pair]:
    for family, actions in SUBSCRIBED.items():
        for action in actions:
            yield family, action
