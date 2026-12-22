"""The default overlay reviews unrequested merge requests of the factory repository only, never billingapi."""
# test-path: cross-cutting — the default seam's review facet, driven by the declared repository row.

import pytest

from teatree.config.repos_row import RepoAction, projects_allowing
from tests._factory_label_forge_kit import FACTORY

pytestmark = pytest.mark.usefixtures("factory_scene")


def test_the_factory_overlay_lists_the_factory_repository_and_not_billingapi() -> None:
    repos = projects_allowing(RepoAction.REVIEW_UNASKED, forge="gitlab")

    assert repos == {FACTORY}
    assert not any(repo.endswith("/billingapi") for repo in repos)
