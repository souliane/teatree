from django.tasks import task

from teatree.core.models import IncomingEvent
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.loop.incoming_event_handling import handle_incoming_event, signal_unstored_event
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.event_reactions.router import reactions_for
from teatree.loops.timer_reconciler import WAKE_PRIORITY
from teatree.task_queues import LOOPS_QUEUE


@task(queue_name=LOOPS_QUEUE, priority=WAKE_PRIORITY)
def wake_incoming_event(event_pk: int) -> str:
    event = IncomingEvent.objects.filter(pk=event_pk).first()
    outcome = handle_incoming_event(event) if event is not None else HandlingOutcome.SKIPPED
    return outcome.value


class RegistryIngestDispatch:
    @staticmethod
    def handles(record: IngestionRecord) -> bool:
        return bool(reactions_for(record.source, record.event_name, record.action))

    @staticmethod
    def process(event: IncomingEvent) -> bool:
        return handle_incoming_event(event) is HandlingOutcome.PROCESSED

    @staticmethod
    def wake(event_pk: int) -> None:
        wake_incoming_event.enqueue(event_pk=event_pk)

    @staticmethod
    def signal(event: IncomingEvent) -> None:
        signal_unstored_event(event)
