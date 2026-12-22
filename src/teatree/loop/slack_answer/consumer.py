"""Who consumes a Slack message is decided here, in code and in one fixed order, before any model reads its words."""

from enum import StrEnum
from typing import TYPE_CHECKING

from teatree.agents.coordinator_audience import is_direct_message_channel
from teatree.core.models import ThreadBinding
from teatree.loop.slack_answer.control_verbs import is_stop
from teatree.loop.slack_answer.coordinator_conversation import reaches_coordinator
from teatree.types import AskerLevel

if TYPE_CHECKING:
    from teatree.loop.slack_answer.coalescing import _Unit


class Consumer(StrEnum):
    REFUSE = "refuse"
    BRAKE = "brake"
    CARD = "card"
    BOUND_TASK = "bound_task"
    NOBODY = "nobody"
    COORDINATOR = "coordinator"


def consumer_of(
    unit: "_Unit",
    level: AskerLevel,
    binding: ThreadBinding | None,
    *,
    about_a_card: bool,
    mentions_bot: bool,
) -> Consumer:
    """The consumer of *unit*; an unreadable binding raises before this, so it never reaches the coordinator."""
    if level is AskerLevel.UNKNOWN:
        return Consumer.REFUSE
    if level is AskerLevel.ADMIN and is_stop(unit.text):
        return Consumer.BRAKE
    if about_a_card and not mentions_bot:
        return Consumer.CARD
    in_coordinator_thread = binding is not None and reaches_coordinator(binding)
    if level is AskerLevel.ADMIN and not reaches_coordinator(binding):
        return Consumer.BOUND_TASK
    if not (mentions_bot or is_direct_message_channel(unit.channel) or in_coordinator_thread):
        return Consumer.NOBODY
    return Consumer.COORDINATOR
