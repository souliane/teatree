"""Every GitLab event the hooks subscribe to reaches a reaction, or is declared settled without one.

A new family, action or pipeline status GitLab starts to report is a pair nobody routed; without this pin it would
settle as ``no_handler`` and nobody would have decided that.
"""

from collections.abc import Iterable, Mapping
from importlib import import_module

from teatree.backends.gitlab.event_vocabulary import (
    HOOK_FLAG_BY_FAMILY,
    SETTLED_WITHOUT_REACTION,
    SUBSCRIBED,
    Pair,
    subscribed_pairs,
)
from teatree.backends.gitlab.project_hooks import HOOK_EVENTS
from teatree.loop.scanners.event_reactions.router import reactions_for

REGISTERED_HANDLERS = import_module("teatree.loop.incoming_event_handling")


def unrouted(pairs: Iterable[Pair], settled: Mapping[Pair, str]) -> list[Pair]:
    return [pair for pair in pairs if not reactions_for("gitlab", *pair) and pair not in settled]


def test_every_subscribed_pair_routes_to_a_reaction_or_is_declared_settled_without_one() -> None:
    assert unrouted(subscribed_pairs(), SETTLED_WITHOUT_REACTION) == []


def test_a_pair_that_routes_to_no_reaction_and_is_not_declared_is_named() -> None:
    assert unrouted([("pipeline", "brand_new_status")], SETTLED_WITHOUT_REACTION) == [("pipeline", "brand_new_status")]


def test_a_declared_pair_is_subscribed_and_has_no_reaction() -> None:
    assert set(SETTLED_WITHOUT_REACTION) <= set(subscribed_pairs())
    assert [pair for pair in SETTLED_WITHOUT_REACTION if reactions_for("gitlab", *pair)] == []


def test_the_hooks_subscribe_exactly_the_families_the_vocabulary_lists() -> None:
    assert set(HOOK_FLAG_BY_FAMILY) == set(SUBSCRIBED)
    assert set(HOOK_EVENTS) == set(HOOK_FLAG_BY_FAMILY.values())
