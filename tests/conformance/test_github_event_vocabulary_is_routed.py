"""Every GitHub event the receiver takes reaches a reaction, or is declared stored without one.

The reactions are written once in GitLab's words; a GitHub event the words table does not map would settle as
``no_handler`` and nobody would have decided that.
"""

from importlib import import_module

from teatree.core.intake.github_events import (
    HOOK_EVENTS,
    LIFECYCLE_EVENT_NAMES,
    REACTION_WORDS,
    STORED_WITHOUT_REACTION,
)
from teatree.loop.scanners.event_reactions.router import reactions_for

#: The registered handlers, the App's ledger handlers among them, register when this module is imported.
REGISTERED_HANDLERS = import_module("teatree.loop.incoming_event_handling")


def test_every_taken_event_routes_to_a_reaction_or_is_declared_stored_without_one() -> None:
    routed = {event for event, action in REACTION_WORDS if reactions_for("github", event, action)}

    assert [event for event in HOOK_EVENTS if event not in routed and event not in STORED_WITHOUT_REACTION] == []


def test_every_mapped_pair_reaches_a_reaction_and_a_declared_event_reaches_none() -> None:
    assert [pair for pair in REACTION_WORDS if not reactions_for("github", *pair)] == []
    assert [event for event in STORED_WITHOUT_REACTION if reactions_for("github", event, "created")] == []


def test_a_pull_request_closed_on_github_settles_as_a_gitlab_merge_or_close_does() -> None:
    gitlab = {reaction.handle for reaction in reactions_for("gitlab", "merge_request", "merge")}

    assert {reaction.handle for reaction in reactions_for("github", "pull_request", "closed")} == gitlab


def test_each_app_lifecycle_event_reaches_its_registered_ledger_handler() -> None:
    assert [
        event
        for event in LIFECYCLE_EVENT_NAMES
        if not reactions_for("github", event, "created") and not reactions_for("github", event, "added")
    ] == []
