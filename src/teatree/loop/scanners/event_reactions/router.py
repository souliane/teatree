"""The one router from an incoming event to its ordered reactions.

Each reaction is written once in GitLab's hook families; it is registered for GitHub too, on the GitHub events and
actions ``core.intake.github_events.REACTION_WORDS`` names in those words, so both forges reach the same handlers.
The registered handlers take their GitHub twins from :func:`github_twins` as well.
"""

from dataclasses import replace

from teatree.core.intake.github_events import github_pairs_for
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions import issues, lifecycle, merge, own_mr, review_request, reviewer

FORGE_REACTIONS: tuple[EventHandler, ...] = (
    *own_mr.REACTIONS,
    *merge.REACTIONS,
    *reviewer.REACTIONS,
    *review_request.REACTIONS,
    *lifecycle.REACTIONS,
    *issues.REACTIONS,
)


def github_twins(reaction: EventHandler) -> tuple[EventHandler, ...]:
    """The reaction registered on each GitHub event and action that names its family and actions."""
    pairs = github_pairs_for(reaction.event_name, reaction.actions)
    return tuple(
        replace(reaction, source="github", event_name=event, actions=actions) for event, actions in pairs.items()
    )


REACTIONS: tuple[EventHandler, ...] = (
    *FORGE_REACTIONS,
    *(twin for reaction in FORGE_REACTIONS for twin in github_twins(reaction)),
)


def reactions_for(source: str, event_name: str, action: str) -> tuple[EventHandler, ...]:
    registered = event_handlers.HANDLERS.lookup(source, event_name, action)
    family = tuple(reaction for reaction in REACTIONS if reaction.matches(source, event_name, action))
    return (registered, *family) if registered is not None else family


def routed_keys() -> frozenset[tuple[str, str]]:
    return event_handlers.HANDLERS.keys() | {(reaction.source, reaction.event_name) for reaction in REACTIONS}
