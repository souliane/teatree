import pytest

from teatree.merge_gates.own_mr_scope import bot_listed_prefixes, owner_merge_prefixes, owner_merge_projects

pytestmark = pytest.mark.usefixtures("factory_scene")

PRODUCT = "example-group/example-product"


def test_the_loop_merges_in_the_repositories_the_row_marks_owner_merge_only() -> None:
    projects = set(owner_merge_projects())

    assert {"example-group/example-client", "example-group/example-translations"} <= projects
    assert not projects & {
        PRODUCT,
        "example-group/skills",
        "example-group/tooling/example-factory",
        "example-group/tooling/billingapi",
        "example-group/infra",
        "example-group/charts",
    }


def test_a_merge_train_repository_lists_the_bots_merge_requests_but_never_the_owners() -> None:
    product = f"https://gitlab.com/{PRODUCT}/"

    assert product in bot_listed_prefixes()
    assert product not in owner_merge_prefixes()
