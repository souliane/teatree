"""The single answer to "which forge repos does this overlay work in?".

The intake scanner uses this scope by default; external outcomes always use it.
"""

from unittest.mock import MagicMock

from teatree.core.overlay_repos import issue_project_slugs, owned_repo_slugs


def _overlay(*, merge_candidates: list[str], followup: list[str], trackers: list[str] | None = None) -> MagicMock:
    overlay = MagicMock()
    overlay.merge_candidate_repo_slugs.return_value = merge_candidates
    overlay.get_followup_repos.return_value = followup
    overlay.get_issue_tracker_projects.return_value = trackers or []
    return overlay


class TestOwnedRepoSlugs:
    def test_unions_merge_candidates_with_followup_repos(self) -> None:
        overlay = _overlay(merge_candidates=["acme/e2e"], followup=["acme/app"])

        assert owned_repo_slugs(overlay) == ("acme/e2e", "acme/app")

    def test_a_repo_declared_on_both_hooks_appears_once(self) -> None:
        overlay = _overlay(merge_candidates=["acme/app"], followup=["acme/app"])

        assert owned_repo_slugs(overlay) == ("acme/app",)

    def test_case_variants_name_one_owned_repo(self) -> None:
        overlay = _overlay(merge_candidates=["Acme/App"], followup=["acme/app"])

        assert owned_repo_slugs(overlay) == ("Acme/App",)

    def test_urls_are_normalised_down_to_owner_slash_repo(self) -> None:
        overlay = _overlay(merge_candidates=["https://github.com/acme/app"], followup=[])

        assert owned_repo_slugs(overlay) == ("acme/app",)

    def test_an_overlay_with_no_declarations_yields_nothing(self) -> None:
        assert owned_repo_slugs(_overlay(merge_candidates=[], followup=[])) == ()

    def test_no_overlay_yields_nothing(self) -> None:
        assert owned_repo_slugs(None) == ()


class TestIssueProjectSlugs:
    def test_appends_the_trackers_to_the_owned_repos_naming_each_project_once(self) -> None:
        overlay = _overlay(merge_candidates=["acme/e2e"], followup=["acme/app"], trackers=["Acme/App", "acme/tracker"])

        assert issue_project_slugs(overlay) == ("acme/e2e", "acme/app", "acme/tracker")
