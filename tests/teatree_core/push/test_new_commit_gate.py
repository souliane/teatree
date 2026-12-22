"""`t3 push` refuses what the commits it adds carry, never what the remote already holds; real git, bare origin."""

import os
from unittest.mock import patch

from teatree.config.cold_reader import SettingRead
from teatree.core.forge_push import push_branch
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.models import ConfigSetting
from teatree.core.push.factory_commit_identity import SETTING_KEY
from teatree.core.push.new_commit_gate import NewCommits
from teatree.deployment_mode import MODE_SETTING, DeploymentMode
from teatree.hooks import bot_push_gate
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from tests._db_failure import database_failure
from tests.teatree_core.push._factory_repo import BOT, PERSON, FactoryRepoCase, banned_namespaces

CO_AUTHOR = "Co-Authored-By: A Person <a.person@example.test>"
FORGE_HOST = "gitlab.example.test"
OWNER_LOGIN = "an-owner"
OWNER = "An Owner <an.owner@work.example.test>"
OWNER_BOT_SHAPED = f"{OWNER_LOGIN} <{OWNER_LOGIN}@users.noreply.{FORGE_HOST}>"
OWNER_ELSEWHERE = "An Owner <other@example.test>"
LOGIN_ELSEWHERE = f"{OWNER_LOGIN} <{OWNER_LOGIN}@elsewhere.example.test>"


class TestAPushThatAddsABannedTrailerIsRefusedWhereverItSits(FactoryRepoCase):
    def _commit_with_a_footer_then_clean_ones(self) -> str:
        self.repo.commit("first", acting_as=BOT)
        self.repo.commit("with-footer", acting_as=BOT, message=f"add with-footer\n\n{CO_AUTHOR}")
        footer_commit = self.repo.git("rev-parse", "HEAD")
        self.repo.commit("tip", acting_as=BOT)
        return footer_commit

    def test_a_co_author_line_in_an_older_commit_refuses_the_push_and_leaves_the_remote_unchanged(self) -> None:
        self.declare()
        footer_commit = self._commit_with_a_footer_then_clean_ones()
        before = self.repo.git("ls-remote", "--heads", "origin")

        outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_REFUSED
        assert footer_commit[:10] in outcome.detail
        assert CO_AUTHOR in outcome.detail
        assert self.repo.git("ls-remote", "--heads", "origin") == before

    def test_the_branch_rebuilt_without_the_line_is_pushed(self) -> None:
        self.declare()
        self._commit_with_a_footer_then_clean_ones()
        assert not push_branch(repo=self.repo.path).ok
        self.repo.git("reset", "-q", "--hard", "HEAD~2")
        self.repo.commit("with-footer", acting_as=BOT)

        outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == self.repo.git("ls-remote", "origin", "refs/heads/topic").split()[0]

    def test_a_closing_keyword_is_refused_for_a_destination_an_overlay_bans_and_allowed_elsewhere(self) -> None:
        self.declare()
        self.repo.commit("closing", acting_as=BOT, message="add closing\n\nCloses #12")

        with banned_namespaces("*"):
            refused = push_branch(repo=self.repo.path)
        with banned_namespaces("some-other-group/*"):
            allowed = push_branch(repo=self.repo.path)

        assert not refused.ok
        assert "Closes #12" in refused.detail
        assert allowed.ok, allowed.detail


class TestWhatTheRemoteAlreadyHoldsIsNeverAnsweredFor(FactoryRepoCase):
    def test_a_person_commit_and_a_forge_merge_commit_already_there_do_not_refuse_a_new_bot_commit(self) -> None:
        self.declare()
        self.enterContext(banned_namespaces("*"))
        self.repo.commit("pushed-by-colleague", acting_as=PERSON)
        self.repo.git("push", "-q", "origin", "topic")
        pushed_person_commit = self.repo.git("rev-parse", "HEAD")
        self.repo.git("checkout", "-q", "-b", "x", "main")
        self.repo.commit("x-work", acting_as=PERSON)
        self.repo.git("checkout", "-q", "main")
        self.repo.git(
            "merge", "-q", "--no-ff", "-m", "Merge branch 'x' into 'main'\n\nCloses #956", "x", acting_as=PERSON
        )
        forge_merge = self.repo.git("rev-parse", "HEAD")
        self.repo.git("push", "-q", "origin", "main")
        self.repo.git("checkout", "-q", "topic")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge main", "main", acting_as=BOT)
        self.repo.commit("by-the-factory", acting_as=BOT)
        remote_before = self.repo.git("ls-remote", "--heads", "origin")

        outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self.repo.git("rev-parse", "HEAD~1^1") == pushed_person_commit, "no history was rewritten"
        assert self.repo.git("ls-remote", "--heads", "origin") != remote_before
        assert self.repo.git("ls-remote", "origin", "refs/heads/main").split()[0] == forge_merge

    def test_a_push_that_adds_no_commit_is_not_refused_for_the_commits_already_pushed(self) -> None:
        self.declare()
        self.repo.commit("pushed-by-colleague", acting_as=PERSON, message=f"add it\n\n{CO_AUTHOR}")
        self.repo.git("push", "-q", "origin", "topic")

        outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == self.repo.git("rev-parse", "HEAD")

    def test_a_new_person_commit_is_refused_naming_the_commit_its_identity_and_the_required_one(self) -> None:
        self.declare()
        self.repo.commit("by-colleague", acting_as=PERSON)
        person_commit = self.repo.git("rev-parse", "HEAD")

        outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_REFUSED
        assert person_commit[:10] in outcome.detail
        assert PERSON in outcome.detail
        assert BOT in outcome.detail
        assert self.repo.git("ls-remote", "--heads", "origin").count("refs/heads/topic") == 0


class TestARemoteThatMovedSinceTheLastFetchStillHoldsWhatItHeld(FactoryRepoCase):
    def test_a_branch_that_merged_main_forward_is_not_refused_for_the_commits_main_already_held(self) -> None:
        self.declare()
        self.enterContext(banned_namespaces("*"))
        self.repo.commit("first", acting_as=BOT)
        assert push_branch(repo=self.repo.path).ok
        self.repo.advance_remote_main("on-main", message=f"add on-main\n\nCloses #7\n\n{CO_AUTHOR}")
        self.repo.git("fetch", "-q", "origin")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge main", "origin/main", acting_as=BOT)
        self.repo.advance_remote_main("moved-again")
        self.repo.commit("second", acting_as=BOT)

        outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self.repo.git("ls-remote", "origin", "refs/heads/topic").split()[0] == self.repo.git("rev-parse", "HEAD")

    def test_a_new_branch_cut_from_a_main_that_has_since_moved_is_pushed(self) -> None:
        self.declare()
        self.repo.commit("by-the-factory", acting_as=BOT)
        self.repo.advance_remote_main("moved")

        outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self.repo.git("ls-remote", "origin", "refs/heads/topic").split()[0] == self.repo.git("rev-parse", "HEAD")


class TestThePushedBranchIsTheOneChecked(FactoryRepoCase):
    def _branch_off_head_with(self, name: str, *, acting_as: str, committing_as: str = "") -> str:
        self.repo.git("branch", "-f", name, "main")
        self.repo.git("checkout", "-q", name)
        self.repo.commit(f"{name}-work", acting_as=acting_as, committing_as=committing_as)
        tip = self.repo.git("rev-parse", "HEAD")
        self.repo.git("checkout", "-q", "main")
        return tip

    def test_a_new_person_commit_on_a_branch_that_is_not_checked_out_is_refused_and_not_pushed(self) -> None:
        self.declare()
        person_commit = self._branch_off_head_with("salvage", acting_as=PERSON)

        outcome = push_branch(repo=self.repo.path, branch="salvage")

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_REFUSED
        assert person_commit[:10] in outcome.detail
        assert self.repo.git("ls-remote", "--heads", "origin").count("refs/heads/salvage") == 0

    def test_a_factory_commit_signed_by_someone_else_on_a_branch_that_is_not_checked_out_is_re_signed_on_it(
        self,
    ) -> None:
        self.declare()
        self._branch_off_head_with("salvage", acting_as=BOT, committing_as=PERSON)
        checked_out = self.repo.git("rev-parse", "HEAD")

        outcome = push_branch(repo=self.repo.path, branch="salvage")

        assert outcome.ok, outcome.detail
        assert self.repo.signatures("main..salvage") == [f"add salvage-work|{BOT}|{BOT}"]
        assert self.repo.git("rev-parse", "origin/main") == checked_out
        assert self.repo.git("ls-remote", "origin", "refs/heads/salvage").split()[0] == self.repo.git(
            "rev-parse", "salvage"
        )


class TestARemoteThatCannotBeListedRefusesThePush(FactoryRepoCase):
    def test_an_unlistable_remote_is_refused_with_the_reason_never_read_as_holding_nothing(self) -> None:
        self.declare()
        self.repo.commit("by-the-factory", acting_as=BOT)
        self.repo.git("remote", "set-url", "origin", str(self.repo.path.parent / "gone.git"))

        outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT
        assert "could not list the heads" in outcome.detail
        assert "nothing was pushed" in outcome.detail


class TestTheOwnNamespaceAcceptsOnlyTheIdentityTheFactoryCommitsAs(FactoryRepoCase):
    def _arm(self, mode: DeploymentMode) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: mode}))
        self.enterContext(banned_namespaces())
        self.enterContext(
            patch.object(
                bot_push_gate.cold_reader,
                "read_setting_confirmed",
                return_value=SettingRead({FORGE_HOST: [OWNER_LOGIN]}, readable=True),
            )
        )
        self.enterContext(patch.object(bot_push_gate, "_credential_login", return_value=OWNER_LOGIN))
        self.held = RemoteHoldings(tips=(self.repo.git("rev-parse", "main"),), listed=True)
        self.enterContext(patch.object(bot_push_gate, "remote_holdings", return_value=self.held))

    def _verdict(self, namespace: str = OWNER_LOGIN) -> PushVerdict:
        url = f"https://{FORGE_HOST}/{namespace}/smoke.git"
        forge = ForgeGit(str(self.repo.path), push_to=ForgeAddress(url, f"{FORGE_HOST}/{namespace}/smoke"))
        return NewCommits(forge, "HEAD", self.held).verdict(self.repo.git("rev-parse", "HEAD"), token="owner-key")

    def test_a_push_to_a_namespace_that_is_not_a_bots_never_asks_who_signs(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.repo.commit("by-colleague", acting_as=PERSON)

        with patch("teatree.core.push.new_commit_gate.own_namespace_signer", side_effect=AssertionError("asked")):
            verdict = self._verdict("a-team")

        assert verdict.failure is PushFailure.NONE, verdict.detail

    def test_a_personal_instance_pushes_its_persons_commits_to_the_persons_own_namespace(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.declare(OWNER)
        self.repo.commit("by-the-instance", acting_as=OWNER)

        verdict = self._verdict()

        assert verdict.failure is PushFailure.NONE, verdict.detail

    def test_a_personal_instance_refuses_a_commit_someone_else_made_naming_its_identity(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.declare(OWNER)
        self.repo.commit("by-the-instance", acting_as=OWNER)
        self.repo.commit("by-colleague", acting_as=PERSON)

        verdict = self._verdict()

        assert verdict.failure is PushFailure.GATE_REFUSED
        sha = self.repo.git("rev-parse", "HEAD")[:12]
        assert f"commit ({sha}) not authored and committed as {OWNER}" in verdict.detail

    def test_a_personal_instance_refuses_its_persons_name_under_another_address(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.declare(OWNER)
        self.repo.commit("as-author", acting_as=OWNER_ELSEWHERE)
        assert self._verdict().failure is PushFailure.GATE_REFUSED

        self.repo.git("reset", "-q", "--hard", "main")
        self.repo.commit("as-committer", acting_as=OWNER, committing_as=OWNER_ELSEWHERE)

        assert self._verdict().failure is PushFailure.GATE_REFUSED

    def test_a_personal_instance_that_declares_no_identity_refuses_even_a_commit_named_after_its_login(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.repo.commit("by-the-login", acting_as=LOGIN_ELSEWHERE)

        verdict = self._verdict()

        assert verdict.failure is PushFailure.GATE_REFUSED, verdict.detail
        assert f"the {SETTING_KEY} setting is empty" in verdict.detail

    def test_a_personal_instance_whose_identity_cannot_be_read_refuses_every_commit(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.declare(OWNER)
        self.repo.commit("by-the-login", acting_as=LOGIN_ELSEWHERE)

        with patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=database_failure()):
            verdict = self._verdict()

        assert verdict.failure is PushFailure.GATE_REFUSED, verdict.detail
        assert f"the {SETTING_KEY} setting could not be read" in verdict.detail

    def test_a_personal_instance_whose_stored_identity_is_malformed_refuses_instead_of_failing(self) -> None:
        self._arm(DeploymentMode.PERSONAL)
        self.declare("An Owner")
        self.repo.commit("by-the-instance", acting_as=OWNER)

        verdict = self._verdict()

        assert verdict.failure is PushFailure.GATE_REFUSED, verdict.detail
        assert "must read" in verdict.detail

    def test_a_company_instance_accepts_its_bot_and_refuses_the_declared_identity_when_it_is_not_the_bot(
        self,
    ) -> None:
        self._arm(DeploymentMode.COMPANY)
        self.declare(OWNER)
        self.repo.commit("by-the-bot", acting_as=OWNER_BOT_SHAPED)
        assert self._verdict().failure is PushFailure.NONE

        self.repo.commit("by-the-declared-identity", acting_as=OWNER)

        assert f"not authored and committed as the bot login {OWNER_LOGIN}" in self._verdict().detail
