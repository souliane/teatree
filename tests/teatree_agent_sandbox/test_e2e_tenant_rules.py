"""The tenant rules an instance declares on its e2e suite pick the customer and the app of a run, or refuse to guess."""

import pytest

from teatree.agent_sandbox.e2e_tenant_rules import (
    CustomerEvidence,
    E2eCustomerUncertainError,
    E2eTenant,
    E2eTenantUnavailableError,
    TenantRules,
    TenantRulesError,
    chosen_customer,
    resolve_tenant,
)
from tests._e2e_suite_kit import TENANT_TABLE

TABLE: dict[str, object] = {
    **TENANT_TABLE,
    "app_paths": r"^(?:apps|packages)/(?P<app>storefront|backoffice|reporting)/",
}
RULES = TenantRules.from_table(TABLE)
KNOWN = frozenset({"acme", "globex", "stark", "starkoutlet", "initech", "zetabuero"})
RUNNING_AS = TenantRules.from_table({**TABLE, "runs_as": {"stark": "starkoutlet", "starkfamily": "starkoutlet"}})


class TestTheCustomerIsCertainOrNothing:
    @pytest.mark.parametrize(
        ("evidence", "customer"),
        [
            (CustomerEvidence(("ui", "Shop: Globex"), "a change", ""), "globex"),
            (CustomerEvidence(("Shop: Stark Outlet",), "", "Stark Outlet asks for it"), "starkoutlet"),
            (CustomerEvidence(("Shop: Zeta-Büro",), "", ""), "zetabuero"),
            (CustomerEvidence((), "Initech: the order page", "only for initech"), "initech"),
            (CustomerEvidence((), "a change", "for every customer"), "acme"),
        ],
    )
    def test_a_label_the_text_or_the_default_names_one_customer(
        self, evidence: CustomerEvidence, customer: str
    ) -> None:
        assert evidence.customer(RULES, KNOWN) == customer

    @pytest.mark.parametrize(
        ("evidence", "problem"),
        [
            (CustomerEvidence(("Shop: Globex",), "", "Initech needs it too"), "globex and initech"),
            (CustomerEvidence(("Shop: Wonka",), "", ""), "does not know"),
            (CustomerEvidence((), "Stark needs it", ""), "also lists its brand starkoutlet"),
        ],
    )
    def test_conflicting_unknown_or_brand_evidence_is_refused_and_never_guessed(
        self, evidence: CustomerEvidence, problem: str
    ) -> None:
        with pytest.raises(E2eCustomerUncertainError, match=problem):
            evidence.customer(RULES, KNOWN)

    def test_without_the_default_in_the_suite_a_ticket_naming_none_is_refused_without_a_question(self) -> None:
        with pytest.raises(E2eTenantUnavailableError, match="acme, the default") as raised:
            CustomerEvidence((), "", "").customer(RULES, KNOWN - {"acme"})

        assert not isinstance(raised.value, E2eCustomerUncertainError)

    def test_a_reply_picks_the_one_customer_it_names_else_the_default(self) -> None:
        assert chosen_customer("run it on Initech please", RULES, KNOWN) == "initech"
        assert chosen_customer("any convenient one", RULES, KNOWN) == "acme"
        assert chosen_customer("globex or initech", RULES, KNOWN) == "acme"


class TestANameTheRulesRunAsACustomerSignsInAsIt:
    @pytest.mark.parametrize(
        ("evidence", "customer"),
        [
            (CustomerEvidence(("Shop: Stark",), "", "Stark needs it"), "starkoutlet"),
            (CustomerEvidence((), "Stark and Stark Outlet", ""), "starkoutlet"),
            (CustomerEvidence((), "Stark Family asks for it", ""), "starkoutlet"),
        ],
    )
    def test_a_label_or_text_naming_it_settles_on_its_customer(self, evidence: CustomerEvidence, customer: str) -> None:
        assert evidence.customer(RUNNING_AS, KNOWN) == customer

    def test_a_reply_naming_it_picks_its_customer(self) -> None:
        assert chosen_customer("run it on Stark", RUNNING_AS, KNOWN) == "starkoutlet"
        assert chosen_customer("Stark or Stark Outlet", RUNNING_AS, KNOWN) == "starkoutlet"

    def test_an_owner_run_as_itself_is_not_asked_about_its_brand(self) -> None:
        rules = TenantRules.from_table({**TABLE, "runs_as": {"stark": "stark"}})

        assert CustomerEvidence((), "Stark needs it", "").customer(rules, KNOWN) == "stark"

    def test_a_target_the_suite_does_not_know_stops_only_the_tickets_naming_it(self) -> None:
        rules = TenantRules.from_table({**TABLE, "runs_as": {"stark": "umbrella"}})

        with pytest.raises(E2eTenantUnavailableError, match="umbrella") as raised:
            CustomerEvidence((), "Stark needs it", "").customer(rules, KNOWN)

        assert not isinstance(raised.value, E2eCustomerUncertainError)
        assert CustomerEvidence((), "Initech needs it", "").customer(rules, KNOWN) == "initech"


class TestTheAppIsTheOneTheDiffChanges:
    def test_the_changed_app_else_the_default(self) -> None:
        assert resolve_tenant(RULES, "globex", ["packages/backoffice/x.ts", "packages/common/y.ts"]) == E2eTenant(
            "globex", "backoffice"
        )
        assert resolve_tenant(RULES, "globex", ["packages/common/y.ts"]) == E2eTenant("globex", "storefront")

    def test_a_diff_changing_two_apps_is_refused_naming_them(self) -> None:
        with pytest.raises(E2eTenantUnavailableError, match="backoffice and storefront"):
            resolve_tenant(RULES, "globex", ["apps/storefront/a.ts", "apps/backoffice/b.ts"])

    def test_an_app_no_run_serves_is_refused(self) -> None:
        with pytest.raises(E2eTenantUnavailableError, match="reporting, which no run serves"):
            resolve_tenant(RULES, "globex", ["apps/reporting/a.ts"])

    def test_the_grant_is_the_tenant_then_the_app(self) -> None:
        assert E2eTenant("globex", "backoffice").grant() == "globex backoffice"


class TestTheRulesAreReadFromTheSuitesTable:
    def test_the_customers_are_the_ones_the_suite_file_lists(self) -> None:
        suite_file = 'export const SHOPS = {\n  acme: shopLogin("acme"),\n};\n'

        assert RULES.known_customers(suite_file) == frozenset({"acme"})

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            ({"default_customer": ""}, "default_customer"),
            ({"customers_pattern": r"(?P<name>\w+)"}, "'customer' group"),
            ({"app_paths": "("}, "no regular expression"),
            ({"served_apps": "storefront"}, "list of names"),
            ({"brands": ["starkoutlet"]}, "brands"),
            ({"runs_as": ["starkoutlet"]}, "runs_as"),
            ({"runs_as": {"stark": ""}}, "runs_as"),
        ],
    )
    def test_a_table_the_rules_cannot_read_is_refused_naming_the_key(
        self, change: dict[str, object], problem: str
    ) -> None:
        with pytest.raises(TenantRulesError, match=problem):
            TenantRules.from_table({**TABLE, **change})
