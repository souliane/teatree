"""The tenant and app an e2e run points at, by the rules the instance declares on its e2e suite.

The suite's ``e2e_repos`` entry carries a ``tenant`` table: the label prefix that names a customer, the file and
pattern that list the customers the suite knows, the default customer, the aliases a customer's data also serves, the
customer a run signs in as when a ticket names a given name, the pattern that reads the app from a changed path, the
default app and the apps a run can serve.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

CUSTOMER_UNCERTAIN: Final = "e2e_customer_uncertain:"
CUSTOMER_UNREAD: Final = "e2e_customer_unread:"
_UMLAUTS: Final = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_WORD: Final = re.compile(r"[a-z0-9]+")
# "Acme North One" names acmenorthone: a customer is up to this many words of the text.
_NAME_WORDS: Final = 3


class E2eTenantUnavailableError(RuntimeError):
    """The tenant an e2e run signs in to cannot be settled."""


class E2eCustomerUncertainError(E2eTenantUnavailableError):
    def __init__(self, problem: str, candidates: Iterable[str] = ()) -> None:
        self.problem, self.candidates = problem, tuple(sorted(candidates))
        super().__init__(f"{CUSTOMER_UNCERTAIN} {problem}, so no e2e runs until an admin replies to its card")


class TenantRulesError(ValueError):
    """The suite's ``tenant`` table is not one the rules can be read from."""


def _text(table: Mapping[str, object], key: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        msg = f"the e2e suite's tenant table needs a non-empty text {key!r}"
        raise TenantRulesError(msg)
    return value


def _pattern(table: Mapping[str, object], key: str, group: str) -> re.Pattern[str]:
    try:
        pattern = re.compile(_text(table, key))
    except re.error as exc:
        msg = f"the e2e suite's tenant {key!r} is no regular expression: {exc}"
        raise TenantRulesError(msg) from exc
    if group not in pattern.groupindex:
        msg = f"the e2e suite's tenant {key!r} names no {group!r} group"
        raise TenantRulesError(msg)
    return pattern


def _mapping(table: Mapping[str, object], key: str, maps: str) -> Mapping[str, object]:
    value = table.get(key, {})
    if not isinstance(value, Mapping):
        msg = f"the e2e suite's tenant {key!r} must map {maps}"
        raise TenantRulesError(msg)
    return value


def _names(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        msg = f"the e2e suite's tenant {key!r} must be a list of names"
        raise TenantRulesError(msg)
    return tuple(value)


@dataclass(frozen=True, slots=True)
class TenantRules:
    customer_label: str
    default_customer: str
    customers_file: str
    customers_pattern: re.Pattern[str]
    app_paths: re.Pattern[str]
    default_app: str
    served_apps: frozenset[str]
    brands: Mapping[str, frozenset[str]] = field(default_factory=dict)
    runs_as: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_table(cls, table: Mapping[str, object]) -> "TenantRules":
        brands = _mapping(table, "brands", "a customer to its brands")
        runs_as = _mapping(table, "runs_as", "a name to the customer its e2e run signs in as")
        if not all(isinstance(customer, str) and customer for customer in runs_as.values()):
            msg = "the e2e suite's tenant 'runs_as' must name a customer for each name"
            raise TenantRulesError(msg)
        return cls(
            customer_label=_text(table, "customer_label"),
            default_customer=_text(table, "default_customer"),
            customers_file=_text(table, "customers_file"),
            customers_pattern=_pattern(table, "customers_pattern", "customer"),
            app_paths=_pattern(table, "app_paths", "app"),
            default_app=_text(table, "default_app"),
            served_apps=frozenset(_names(table.get("served_apps"), "served_apps")),
            brands={str(owner): frozenset(_names(listed, f"brands.{owner}")) for owner, listed in brands.items()},
            runs_as={str(name): str(customer) for name, customer in runs_as.items()},
        )

    def known_customers(self, suite_file: str) -> frozenset[str]:
        return frozenset(found["customer"] for found in self.customers_pattern.finditer(suite_file))

    def brands_of(self, customer: str) -> frozenset[str]:
        """The brands whose data *customer* owns, itself excluded."""
        return self.brands.get(customer, frozenset())

    def names_in(self, text: str, known: frozenset[str]) -> frozenset[str]:
        return named_customers(text, known | frozenset(self.runs_as))

    def signed_in_as(self, names: Iterable[str], known: frozenset[str]) -> frozenset[str]:
        signed = {name: self.runs_as.get(name, name) for name in names}
        if outside := sorted(
            f"{name} as {to}" for name, to in signed.items() if name in self.runs_as and to not in known
        ):
            msg = f"the e2e suite's tenant rules run {', '.join(outside)}, a customer the suite does not know"
            raise E2eTenantUnavailableError(msg)
        return frozenset(signed.values())

    def apps_of(self, paths: Iterable[str]) -> frozenset[str]:
        return frozenset(found["app"] for path in paths if (found := self.app_paths.match(path)))


@dataclass(frozen=True, slots=True)
class E2eTenant:
    tenant: str
    app: str

    def grant(self) -> str:
        """The run's tenant setting: ``"<tenant> <app>"``, split into the tenant and app variables in its pod."""
        return f"{self.tenant} {self.app}"


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold().translate(_UMLAUTS))


def customer_name(text: str) -> str:
    return "".join(_words(text))


def named_customers(text: str, known: frozenset[str]) -> frozenset[str]:
    """The known customers *text* names, the longest name winning where one contains another."""
    words, named, start = _words(text), set[str](), 0
    while start < len(words):
        found = next(
            (
                (joined, count)
                for count in range(_NAME_WORDS, 0, -1)
                if (joined := "".join(words[start : start + count])) in known
            ),
            None,
        )
        if found is not None:
            named.add(found[0])
        start += found[1] if found is not None else 1
    return frozenset(named)


@dataclass(frozen=True, slots=True)
class CustomerEvidence:
    """What a ticket says about its customer: its labels, its title and its description."""

    labels: tuple[str, ...]
    title: str
    description: str

    def customer(self, rules: TenantRules, known: frozenset[str]) -> str:
        """The one customer the labels and text agree on, the default when they name none; other evidence is refused."""
        labelled = {
            customer_name(label.removeprefix(rules.customer_label))
            for label in self.labels
            if label.startswith(rules.customer_label)
        }
        named = rules.names_in(f"{self.title}\n{self.description}", known)
        unsettled = named - labelled - rules.runs_as.keys()
        labelled, named = rules.signed_in_as(labelled, known), rules.signed_in_as(named, known)
        if brands := {name: listed for name in unsettled if (listed := rules.brands_of(name) & known)}:
            msg = "; ".join(
                f"the ticket names {name}, and the suite also lists its brand {', '.join(sorted(listed))}"
                for name, listed in sorted(brands.items())
            )
            raise E2eCustomerUncertainError(msg, labelled | named | set().union(*brands.values()))
        if unknown := labelled - known:
            msg = f"the ticket's label names {', '.join(sorted(unknown))}, a customer the e2e suite does not know"
            raise E2eCustomerUncertainError(msg, (labelled & known) | named)
        found = labelled | named
        if not found:
            if rules.default_customer not in known:
                msg = (
                    f"the ticket names no customer and the e2e suite does not declare {rules.default_customer}, "
                    "the default"
                )
                raise E2eTenantUnavailableError(msg)
            return rules.default_customer
        if len(found) > 1:
            msg = f"the ticket names {' and '.join(sorted(found))}"
            raise E2eCustomerUncertainError(msg, found)
        return next(iter(found))


def chosen_customer(reply: str, rules: TenantRules, known: frozenset[str]) -> str:
    """The one customer *reply* names, else the default: any reply settles the choice."""
    named = rules.signed_in_as(rules.names_in(reply, known), known)
    return next(iter(named)) if len(named) == 1 else rules.default_customer


def resolve_tenant(rules: TenantRules, customer: str, changed_paths: Iterable[str] = ()) -> E2eTenant:
    """The named customer on the app the diff changes; the default app when it changes none, refused for two."""
    apps = rules.apps_of(changed_paths)
    if len(apps) > 1:
        msg = f"the diff changes the {' and '.join(sorted(apps))} apps; name the one app this e2e run covers"
        raise E2eTenantUnavailableError(msg)
    tenant = customer.strip().lower()
    if not tenant:
        msg = "no customer is named for this e2e run"
        raise E2eCustomerUncertainError(msg)
    app = next(iter(apps), rules.default_app)
    if app not in rules.served_apps:
        msg = f"the {tenant} tenant names the app {app}, which no run serves"
        raise E2eTenantUnavailableError(msg)
    return E2eTenant(tenant, app)
