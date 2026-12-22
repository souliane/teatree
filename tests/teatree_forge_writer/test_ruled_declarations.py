"""The writer rules govern the colleagues' repositories the row declares, and every project while it cannot be read."""

import pytest

from teatree.forge_writer.owner_request import is_product_repository
from teatree.forge_writer.rules import rest
from teatree.forge_writer.rules.ruled import is_ruled_project, ruled_project_of_remote
from tests._declared_repos import pin_row
from tests._ruled_repos_kit import PRODUCT

OTHER = "example-group/elsewhere"


def test_a_colleagues_repository_is_ruled_and_another_is_not() -> None:
    assert is_ruled_project(PRODUCT)
    assert is_product_repository(f"https://gitlab.com/{PRODUCT}/-/merge_requests/3")
    assert not is_ruled_project(OTHER)
    assert "repos.repositories" in rest.refusal(OTHER, "pipeline")
    assert "refused on" in rest.refusal(PRODUCT, "pipeline")


def test_while_the_row_cannot_be_read_every_project_is_ruled(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, None, readable=False)

    assert is_ruled_project(OTHER)
    assert ruled_project_of_remote(f"https://gitlab.com/{OTHER}.git") == OTHER
    assert "refused on" in rest.refusal(OTHER, "pipeline")
    assert not is_ruled_project("")
