"""Which org function reviews a repo, and where its review requests go.

The triage ladder dispatches its nag interval on
:class:`teatree.core.review.mr_triage.RepoOwner`. Anything the table does not name is the
patient owner and has no review route.
"""

import pytest

from teatree.core.review.mr_triage import RepoOwner as CoreRepoOwner
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory
from teatree.seam_default.repos import RepoOwner, declared_repos, repo_owner_for_slug, repo_review_for_slug

pytestmark = pytest.mark.usefixtures("factory_scene")


class TestOwnershipIsDeclaredNotGuessed:
    def test_the_overlay_re_exports_the_core_enum_itself(self) -> None:
        """A structurally-identical copy would drift; the ladder must dispatch on this exact type."""
        assert RepoOwner is CoreRepoOwner

    def test_every_spec_declares_an_owner(self) -> None:
        undeclared = [spec.name for spec in declared_repos().specs if not isinstance(spec.owner, RepoOwner)]

        assert undeclared == []

    def test_every_spec_declares_its_review_route(self) -> None:
        undeclared = [
            spec.name
            for spec in declared_repos().specs
            if not isinstance(spec.review, ReviewChannel | ReviewedByFactory)
        ]

        assert undeclared == []


class TestReviewRouteIsDeclaredNotDerived:
    def test_an_unknown_repo_has_a_patient_owner_and_no_route(self) -> None:
        """The control the DEVOPS default would break.

        An unknown repo owns the patient nag interval, so a route read off
        ``repo_owner_for_slug`` would cover every repo the table does not name.
        """
        assert repo_owner_for_slug("some-org/never-heard-of-it") is RepoOwner.UNLISTED
        assert repo_review_for_slug("some-org/never-heard-of-it") is None


class TestOwnerBySlug:
    def test_a_full_project_path_resolves_the_same_as_the_bare_name(self) -> None:
        table = declared_repos()
        by_path = {name: repo_owner_for_slug(path) for name, path in table.project_path_by_name.items()}

        assert by_path == {spec.name: spec.owner for spec in table.specs}

    def test_an_unknown_slug_fails_patient(self) -> None:
        """Never ENGINEERING: an unknown repo must not be nagged on the impatient interval."""
        assert repo_owner_for_slug("some-org/never-heard-of-it") is RepoOwner.UNLISTED
        assert repo_owner_for_slug("") is RepoOwner.UNLISTED

    def test_a_foreign_repo_sharing_a_basename_is_not_claimed(self) -> None:
        assert repo_owner_for_slug("other-org/charts") is RepoOwner.UNLISTED
        assert repo_owner_for_slug("other-org/example-product") is RepoOwner.UNLISTED
