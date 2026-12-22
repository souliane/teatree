"""Hold the consented-approve resolver for one test, then put back exactly what was registered before."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from teatree.core.modelkit.gate_registry import CONSENTED_APPROVE, RESOLVER, get_resolver, register_resolver, unregister

type ConsentedApprove = Callable[[str, int], tuple[str, int]]


@contextmanager
def _restoring() -> Iterator[None]:
    try:
        previous = get_resolver(CONSENTED_APPROVE)
    except KeyError:
        previous = None
    try:
        yield
    finally:
        if previous is None:
            unregister(RESOLVER, CONSENTED_APPROVE)
        else:
            register_resolver(CONSENTED_APPROVE, previous)


@contextmanager
def no_consented_approve() -> Iterator[None]:
    """A recorded consent then takes the operator's own grant, as a worker without the ops app would."""
    with _restoring():
        unregister(RESOLVER, CONSENTED_APPROVE)
        yield


@contextmanager
def consented_approve_through(route: ConsentedApprove) -> Iterator[None]:
    with _restoring():
        register_resolver(CONSENTED_APPROVE, route)
        yield
