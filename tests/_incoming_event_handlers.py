from collections.abc import Callable
from contextlib import AbstractContextManager
from importlib import import_module
from unittest.mock import patch

from teatree.core.models import IncomingEvent, Loop, Mode, ModeOverride, Prompt
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler, HandlerRegistry
from teatree.task_queues import tasks_setting

STUB_LOOP = "stub-forge-events"
STUB_SOURCE = "gitlab"
STUB_EVENT = "release"
STUB_ACTION = "create"
STUB_OTHER_EVENT = "wiki_page"
ISSUE_URL = "https://gitlab.example/acme/widgets/-/issues/7"
TASKS_SETTING = tasks_setting()

type Handle = Callable[[IncomingEvent], list[ScanSignal]]


def starts_ticket(event: IncomingEvent) -> list[ScanSignal]:
    return [
        ScanSignal(
            kind="issue_intake.admitted",
            summary=f"stub handled {event.idempotency_key}",
            payload={"issue_url": ISSUE_URL, "auto_start": True, "overlay": ""},
        )
    ]


def raises(event: IncomingEvent) -> list[ScanSignal]:
    msg = f"stub failure on {event.idempotency_key}"
    raise RuntimeError(msg)


def registry_of(*handlers: EventHandler) -> AbstractContextManager[HandlerRegistry]:
    # The production handlers register on import; imported first under the patch, they would land in this registry.
    import_module("teatree.loop.incoming_event_handling")
    registry = HandlerRegistry()
    for handler in handlers:
        registry.register(handler)
    return patch.object(event_handlers, "HANDLERS", registry)


def review_handler(handle: Handle = starts_ticket, *, loop: str = STUB_LOOP) -> EventHandler:
    return EventHandler(
        source=STUB_SOURCE,
        event_name=STUB_EVENT,
        actions=frozenset({STUB_ACTION}),
        loop=loop,
        handle=handle,
    )


def issues_handler(handle: Handle = starts_ticket, *, loop: str = STUB_LOOP) -> EventHandler:
    return EventHandler(source=STUB_SOURCE, event_name=STUB_OTHER_EVENT, loop=loop, handle=handle)


def registered(handle: Handle = starts_ticket, *, loop: str = STUB_LOOP) -> AbstractContextManager[HandlerRegistry]:
    return registry_of(review_handler(handle, loop=loop))


def loop_row(name: str = STUB_LOOP) -> Loop:
    prompt, _ = Prompt.objects.get_or_create(name=f"{name}-prompt", defaults={"body": "x"})
    return Loop.objects.update_or_create(
        name=name, defaults={"delay_seconds": 60, "prompt": prompt, "script": "", "enabled": None}
    )[0]


def preset_admitting(name: str = STUB_LOOP, *, admitted: bool, also: tuple[str, ...] = ()) -> None:
    Mode.objects.update_or_create(name="stub-preset", defaults={"entries": dict.fromkeys((name, *also), admitted)})
    ModeOverride.objects.set_override("stub-preset", reason="test override")


def pending_review_event(key: str = "gitlab:d-1", **fields: object) -> IncomingEvent:
    defaults: dict[str, object] = {
        "source": IncomingEvent.Source.GITLAB,
        "event_name": STUB_EVENT,
        "action": STUB_ACTION,
        "origin": IncomingEvent.Origin.WEBHOOK,
        "repo_key": "gitlab:101",
        "body": "approved",
        "payload_json": {"object_attributes": {"action": STUB_ACTION}},
        "idempotency_key": key,
    }
    return IncomingEvent.objects.create(**(defaults | fields))
