"""A product repository is recognised in every spelling of its project, and what names no project fails closed."""

import pytest

from teatree.forge_writer.owner_request import is_product_repository

PRODUCT = "example-group/example-product"
SPELLINGS = (
    PRODUCT,
    "Example-Group/Example-Product",
    "EXAMPLE-GROUP/EXAMPLE-PRODUCT",
    f"{PRODUCT}/",
    f"/{PRODUCT}/",
    f"{PRODUCT}.git",
    "example-group%2Fexample-product",
    f"https://gitlab.com/{PRODUCT}",
    f"https://gitlab.com/{PRODUCT}.git",
    "https://GitLab.com/Example-Group/Example-Product.git",
    f"https://gitlab.com/{PRODUCT}/",
    f"https://user:token@gitlab.com/{PRODUCT}.git",
    f"ssh://git@gitlab.com/{PRODUCT}.git",
    f"git@gitlab.com:{PRODUCT}.git",
    f"https://gitlab.com/{PRODUCT}/-/merge_requests/12",
)
OTHER_PRODUCTS = ("example-group/example-client", "example-group/example-translations")
NAMES_NO_PROJECT = (
    "",
    "   ",
    "123",
    "example-product",
    "/",
    "not a project path",
    "https://example.com/example-group/example-product.git",
    "https://gitlab.com/",
    "https://gitlab.com@evil.example/example-group/example-product.git",
    "/home/user/workspace/example-product",
    "example-group//example-product",
)


@pytest.mark.parametrize("spelling", list(SPELLINGS))
def test_every_spelling_of_a_product_repository_is_a_product_repository(spelling: str) -> None:
    assert is_product_repository(spelling)


@pytest.mark.parametrize("path", list(OTHER_PRODUCTS))
@pytest.mark.parametrize("variant", ["{}", "{}/", "{}.git", "https://gitlab.com/{}.git"])
def test_the_other_product_repositories_are_recognised_in_the_same_spellings(path: str, variant: str) -> None:
    assert is_product_repository(variant.format(path))


@pytest.mark.parametrize("ref", list(NAMES_NO_PROJECT))
def test_what_names_no_project_fails_closed(ref: str) -> None:
    assert is_product_repository(ref)


@pytest.mark.parametrize(
    "ref",
    [
        "example-group/example-factory",
        "Example-Group/Example-Factory/",
        "https://gitlab.com/example-group/example-factory.git",
        "example-group/example-product-tools",
    ],
)
def test_a_well_formed_project_that_is_not_ruled_stays_a_factory_repository(ref: str) -> None:
    assert not is_product_repository(ref)
