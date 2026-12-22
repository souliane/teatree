"""Call-time registry for model-callable functions that live ABOVE the models.

``teatree.core.models`` is the lowest stratum of ``core``; gates, overlay
resolvers, and the cost layer all depend ON the models, so a model that called
them directly would form an intra-``core`` up-edge (invisible to tach inside the
single ``core`` node). The registry inverts the edge: the higher module
registers its callable here at app-ready time, and the model fetches it by name
at call time. The model imports only this leaf (``depends_on = []``), never the
higher module.

One namespaced dict. ``register(kind, name, fn)`` is idempotent — re-registering
the same ``(kind, name)`` overwrites with the new callable, so a second
``AppConfig.ready()`` (test re-entry, ``call_command`` in-process) is a no-op
rather than a duplicate-key error. ``get(kind, name)`` raises a clear
:class:`KeyError` when the registration step never ran, surfacing a wiring bug
loudly instead of silently degrading the FSM gate.
"""

from collections.abc import Callable
from typing import Final

#: The resolver name the coordinator answer contract registers its ``check(reply) -> problems`` under.
REPLY_CHECK = "coordinator_answer_check"
#: The resolver ``settle_at_record`` asks whether an admin's standing order already decides a new card.
STANDING_ORDER = "standing_order"
#: The resolver that saves a task's checkout work on the forge without publishing it; the agents app registers it.
KEEP_CHECKOUT_WORK = "keep_checkout_work"
#: The resolver that releases an operational park of a ticket (``parks.unpark``); the overlay's app registers it.
UNPARK_TICKET = "unpark_ticket"
INVESTIGATE_PARK = "investigate_park"
#: The resolver that approves a merge request as the admin whose recorded consent covers it; the overlay registers it.
CONSENTED_APPROVE = "consented_approve"
#: The resolver that approves a GitHub pull request as the person who consented, through the forge writer.
GITHUB_OPERATOR_APPROVE = "github_operator_approve"

#: The resolver that files an open item of a run's result on the obligation ledger; the overlay's app registers it.
RAISE_OPEN_ITEM = "raise_open_item"

#: The resolver that says whether an obligation id names a row the ledger holds open; the overlay's app registers it.
OPEN_OBLIGATION = "open_obligation"

#: The resolver that says whether a turn's recorded asker is a colleague; the agents app registers it.
ASKED_BY_COLLEAGUE = "asked_by_colleague"

#: The resolver naming the worktree databases no row names that the reclaim rule drops; the ops app registers it.
ORPHAN_DATABASES = "orphan_databases"

#: The resolver that says whether the factory's own forge writes merged a request; the ops app registers it.
FACTORY_MERGED = "factory_merged"

#: The resolver applying an answer to an override-lift card; the loops app registers it.
OVERRIDE_LIFT_APPLIER = "override_lift_applier"

#: The resolver naming the core card kinds whose answer a reader takes when their work runs; the loops app registers it.
ANSWER_READERS = "answer_readers"

#: The resolver that reads which option of a card an admin's typed words pick, by a model; the ops app registers it.
CARD_OPTION_READING = "card_option_reading"

#: The resolver that opens a coordinator conversation on an admin's answer in its card's thread; ops registers it.
CARD_CONVERSATION = "card_conversation"

#: The resolver asking the decision model, for the record, beside a rule core decides; its first argument names the
#: rule's site in ``agents.core_rule_sites.OBSERVERS``, and the agents app registers it.
RULE_DECIDED = "rule_decided"

#: The resolver that says why the ship checks refuse a ticket's change; the ops app registers it for the ship executor.
SHIP_CHANGE_CHECKS: Final = "ship_change_checks"

MATCHING_CLONE = "matching_clone"
STALL_ROUTE: Final = "stall_route"
START_CARD_PRIORITY: Final = "start_card_priority"

GATE: Final = "gate"
RESOLVER: Final = "resolver"

_REGISTRY: dict[tuple[str, str], Callable[..., object]] = {}


def register(kind: str, name: str, fn: Callable[..., object]) -> None:
    """Register *fn* under ``(kind, name)``; idempotent on re-registration."""
    _REGISTRY[kind, name] = fn


def unregister(kind: str, name: str) -> None:
    """Forget ``(kind, name)``, so an optional resolver reads as absent again."""
    _REGISTRY.pop((kind, name), None)


def get(kind: str, name: str) -> Callable[..., object]:
    """Return the callable registered under ``(kind, name)``.

    Raises :class:`KeyError` when nothing is registered — a registration step
    that never ran is a wiring bug, not a silent fallback.
    """
    try:
        return _REGISTRY[kind, name]
    except KeyError:
        msg = (
            f"no {kind!r} registered under {name!r}; the registering package "
            f"(its app-ready import) did not run. Registered {kind}s: "
            f"{sorted(n for k, n in _REGISTRY if k == kind)}"
        )
        raise KeyError(msg) from None


def register_gate(name: str, fn: Callable[..., object]) -> None:
    register(GATE, name, fn)


def get_gate(name: str) -> Callable[..., object]:
    return get(GATE, name)


def register_resolver(name: str, fn: Callable[..., object]) -> None:
    register(RESOLVER, name, fn)


def get_resolver(name: str) -> Callable[..., object]:
    return get(RESOLVER, name)
