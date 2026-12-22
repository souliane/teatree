from importlib import import_module
from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.utils import timezone

from teatree.core.modelkit.gate_registry import ANSWER_READERS, OVERRIDE_LIFT_APPLIER, register_resolver

if TYPE_CHECKING:
    from teatree.core.answering.appliers import ReadElsewhere
    from teatree.core.models import DeferredQuestion, IncomingEvent
    from teatree.core.views._webhook_persistence import IngestDispatch, IngestionRecord


def _registry_dispatch() -> "IngestDispatch":
    return import_module("teatree.loops.incoming_event_wake").RegistryIngestDispatch()


def wake_loop_now(loop: str) -> None:
    now = timezone.now()
    woken = import_module("teatree.core.models").Loop.objects.request_wake(loop, now)
    if woken is not None:
        timer_chains = import_module("teatree.loops.timer_chains")
        timer_chains.refine_successor(loop, run_after=timer_chains.compute_successor_run_after(woken, now))


def apply_override_lift_answer(row: "DeferredQuestion") -> bool:
    return import_module("teatree.loop.scanners.override_lift").apply_answer(row)


def core_answer_readers() -> "dict[str, ReadElsewhere]":
    return import_module("teatree.loops.answer_readers").core_answer_readers()


class DeferredIngestDispatch:
    # ready() runs in every django.setup(); the registry pulls in the loop package, so resolve it on first ingest.
    @staticmethod
    def handles(record: "IngestionRecord") -> bool:
        return _registry_dispatch().handles(record)

    @staticmethod
    def process(event: "IncomingEvent") -> bool:
        return _registry_dispatch().process(event)

    @staticmethod
    def wake(event_pk: int) -> None:
        _registry_dispatch().wake(event_pk)

    @staticmethod
    def signal(event: "IncomingEvent") -> None:
        _registry_dispatch().signal(event)


class LoopsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "teatree.loops"
    verbose_name = "TeaTree Loops"

    @staticmethod
    def ready() -> None:
        # The persistence module imports models, so it can only load once the app registry is ready.
        persistence = import_module("teatree.core.views._webhook_persistence")
        persistence.set_ingest_dispatch(DeferredIngestDispatch())
        persistence.set_loop_waker(wake_loop_now)
        import_module("teatree.loops.coordinator_wake")
        register_resolver(OVERRIDE_LIFT_APPLIER, apply_override_lift_answer)
        register_resolver(ANSWER_READERS, core_answer_readers)
