"""The banned-trailer policy of a destination, read over real commits."""

from teatree.core.push.commit_trailers import banned_trailer_refusal, closing_references_banned
from tests._control_store import bound_control_store
from tests.teatree_core.push._factory_repo import BOT, FactoryRepoCase, banned_namespaces

BANNED_DESTINATION = "https://gitlab.com/example-group/tooling/example-factory.git"
OTHER_DESTINATION = "https://gitlab.com/some-other-group/app.git"


class TestTheClosingKeywordPolicyFollowsTheOverlaysNamespaces(FactoryRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(banned_namespaces("example-group/*"))

    def _refusal(self, message: str, remote_url: str) -> str:
        self.repo.git("reset", "-q", "--hard", "origin/main")
        self.repo.commit("work", acting_as=BOT, message=message)
        return banned_trailer_refusal(
            self.repo.path,
            tip="HEAD",
            held_tips=self.repo.remote_heads(),
            remote_url=remote_url,
        )

    def test_a_closing_keyword_with_a_reference_is_refused_under_a_banned_namespace_only(self) -> None:
        for footer in ("Closes #12", "Fixes: g/p#3", "Resolves https://gitlab.com/g/p/-/work_items/3"):
            with self.subTest(footer=footer):
                refused = self._refusal(f"add work\n\n{footer}", BANNED_DESTINATION)

                assert footer in refused
                assert "(closing-reference)" in refused
                assert self._refusal(f"add work\n\n{footer}", OTHER_DESTINATION) == ""

    def test_prose_that_only_says_fixes_passes_everywhere(self) -> None:
        assert self._refusal("add work\n\nThis fixes the guard.", BANNED_DESTINATION) == ""

    def test_a_co_author_line_is_refused_for_a_destination_outside_the_namespaces_too(self) -> None:
        refused = self._refusal("add work\n\nCo-Authored-By: A Person <a.person@example.test>", OTHER_DESTINATION)

        assert "(co-authored-by)" in refused
        assert "A Person" in refused

    def test_an_instance_that_bans_no_namespace_allows_every_closing_keyword(self) -> None:
        with banned_namespaces():
            assert self._refusal("add work\n\nCloses #12", BANNED_DESTINATION) == ""

    def test_a_destination_that_names_no_repository_is_banned_when_any_namespace_is(self) -> None:
        assert closing_references_banned("")
        assert not closing_references_banned(OTHER_DESTINATION)


class TestTheClosingKeywordPolicyIsReadFromTheStoredOverlaysRow(FactoryRepoCase):
    def test_a_namespace_the_overlays_row_bans_refuses_a_closing_keyword(self) -> None:
        store = bound_control_store(self)
        store.set_setting("overlays", {"t3-teatree": {"close_trailer_banned_namespaces": ["example-group/*"]}})

        assert closing_references_banned(BANNED_DESTINATION)
        assert not closing_references_banned(OTHER_DESTINATION)


class TestTheRefusalNamesWhatToRemove(FactoryRepoCase):
    def test_the_commits_are_named_by_sha_and_a_pending_message_by_what_it_is(self) -> None:
        self.repo.commit("one", acting_as=BOT, message="add one\n\nCo-Authored-By: One <one@example.test>")
        first = self.repo.git("rev-parse", "HEAD")

        refused = banned_trailer_refusal(
            self.repo.path,
            tip="HEAD",
            held_tips=self.repo.remote_heads(),
            remote_url=OTHER_DESTINATION,
            pending_message="checkpoint\n\nCo-Authored-By: Two <two@example.test>",
        )

        assert f"commit {first[:10]} carries `Co-Authored-By: One <one@example.test>`" in refused
        assert "the message of the commit this call makes carries `Co-Authored-By: Two <two@example.test>`" in refused
        assert refused.endswith("remove the line from each commit message; nothing was pushed")

    def test_a_tip_git_cannot_walk_is_a_refusal_not_a_clean_answer(self) -> None:
        refused = banned_trailer_refusal(self.repo.path, tip="0" * 40, held_tips=(), remote_url=OTHER_DESTINATION)

        assert "could not be read" in refused
