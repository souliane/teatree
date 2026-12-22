"""The classify, answer and delegate path serves registered operators; these modules pin it with the owner route off."""

import pytest

from teatree.loop.slack_answer import cycle
from teatree.loop.slack_answer.consumer import Consumer

_TO_THE_LEGACY_LANE = frozenset({Consumer.COORDINATOR, Consumer.BRAKE, Consumer.NOBODY})

_OWNER_ROUTE_MODULES = frozenset(
    {
        "test_card_thread_coordinator",
        "test_coordinator_keeper",
        "test_orchestration",
        "test_coordinator_route",
        "test_coordinator_conversation",
        "test_coordinator_quick_answer",
        "test_coordinator_seat",
        "test_coordinator_unavailable",
        "test_foreign_operator",
        "test_consumer_of",
        "test_no_ticket_per_slack_reply",
        "test_owner_channel_mention",
        "test_withdrawn_card_replies",
    }
)


@pytest.fixture(autouse=True)
def _operator_path(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.module.__name__.rsplit(".", 1)[-1] not in _OWNER_ROUTE_MODULES:
        monkeypatch.setattr("teatree.loop.slack_answer.cycle.reaches_coordinator", lambda _binding: False)
        real_consumer_of = cycle.consumer_of

        def legacy_consumer_of(*args: object, **kwargs: object) -> Consumer:
            consumer = real_consumer_of(*args, **kwargs)
            return Consumer.BOUND_TASK if consumer in _TO_THE_LEGACY_LANE else consumer

        monkeypatch.setattr(cycle, "consumer_of", legacy_consumer_of)


@pytest.fixture(autouse=True)
def _no_quick_answer_model_turn(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A notice sweep never spawns a real model turn; only the quick-answer tests drive that path, with a fake."""
    if request.module.__name__.rsplit(".", 1)[-1] != "test_coordinator_quick_answer":
        monkeypatch.setattr(
            "teatree.loop.slack_answer.coordinator_unavailable.quick_answer",
            lambda _task, _why, **_kwargs: None,
        )
