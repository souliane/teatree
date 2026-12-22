"""A factory run commits and ships as the factory identity, whatever git config names; real repositories throughout."""

import io
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.push.commit_trailers import without_banned_lines
from teatree.core.push.factory_commit_identity import (
    SETTING_KEY,
    CommitIdentity,
    FactoryCommitIdentityError,
    Reauthored,
    adopt_factory_identity,
    main,
    reauthor_human_commits,
    rewrite_own_messages,
    ship_as_factory,
)
from teatree.deploy_layout import ENTRYPOINT
from teatree.utils.git_containment import gated_write
from tests._db_failure import database_failure
from tests.teatree_core.push._factory_repo import ADMIN, BOT, PERSON, FactoryRepoCase


class ShipCase(FactoryRepoCase):
    def ship(self) -> Reauthored:
        return ship_as_factory(
            self.repo.path, tip="HEAD", held_tips=self.repo.remote_heads(), destination=str(self.repo.origin)
        )


class TestEveryFactoryCommitIsTheBots(FactoryRepoCase):
    def test_a_commit_made_through_the_factory_path_has_the_bot_as_author_and_committer(self) -> None:
        self.declare()
        (self.repo.path / "work").write_text("work")
        self.repo.git("add", "work")

        adopt_factory_identity()
        gated_write.commit(str(self.repo.path), "work")

        assert self.repo.signatures() == [f"work|{BOT}|{BOT}"]

    def test_a_worktree_whose_global_and_local_git_config_name_people_still_commits_as_the_bot(self) -> None:
        self.declare()
        self.repo.git("worktree", "add", "-q", "-b", "wt", str(self.repo.path.parent / "wt"), "origin/main")
        worktree = self.repo.path.parent / "wt"
        (worktree / "work").write_text("work")
        self.repo.git("add", "work", at=worktree)

        adopt_factory_identity()
        gated_write.commit(str(worktree), "work")

        assert self.repo.git("log", "-1", "--format=%an <%ae>|%cn <%ce>", at=worktree) == f"{BOT}|{BOT}"

    def test_an_instance_that_declares_no_identity_commits_as_the_person_git_names(self) -> None:
        (self.repo.path / "work").write_text("work")
        self.repo.git("add", "work")

        assert adopt_factory_identity() is None
        gated_write.commit(str(self.repo.path), "work")

        assert self.repo.signatures() == [f"work|{PERSON}|{PERSON}"]

    def test_a_declaration_that_is_not_a_name_and_an_address_stops_the_run(self) -> None:
        self.declare("just a name")

        with pytest.raises(FactoryCommitIdentityError, match='"Name <email>"'):
            adopt_factory_identity()


class TestTheShipStepReSignsWhatTheFactoryWroteAndNeverRewritesAPersonsCommit(ShipCase):
    def _factory_branch_a_persons_git_config_signed_as_committer(self) -> None:
        self.repo.commit("rebased", acting_as=BOT, committing_as=ADMIN)
        self.repo.commit("clean", acting_as=BOT)
        self.repo.git("checkout", "-q", "main")
        self.repo.commit("main-moves", acting_as=ADMIN)
        self.repo.git("push", "-q", "origin", "main")
        self.repo.git("checkout", "-q", "topic")
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge main", "main", acting_as=BOT, committing_as=ADMIN)
        self.repo.commit("after-merge", acting_as=BOT, committing_as=PERSON)
        self.repo.git("fetch", "-q", "origin")

    def _history_without_committers(self) -> list[str]:
        shown = self.repo.git(
            "log", "--reverse", "--date=raw", "--format=%s|%b|%an|%ae|%ad|%cd|%T|%P", "origin/main..HEAD"
        ).splitlines()
        return [f"{line.rsplit('|', 1)[0]}|{len(line.rsplit('|', 1)[1].split())}" for line in shown]

    def test_a_factory_commit_whose_committer_a_persons_git_config_set_is_re_signed_and_nothing_else_changes(
        self,
    ) -> None:
        self.declare()
        self._factory_branch_a_persons_git_config_signed_as_committer()
        before = (self.repo.git("rev-parse", "HEAD^{tree}"), self._history_without_committers())

        outcome = self.ship()

        assert outcome.rewrote_history
        assert not outcome.refusal
        assert set(self.repo.signatures()) == {
            f"add rebased|{BOT}|{BOT}",
            f"add clean|{BOT}|{BOT}",
            f"merge main|{BOT}|{BOT}",
            f"add after-merge|{BOT}|{BOT}",
        }
        assert (self.repo.git("rev-parse", "HEAD^{tree}"), self._history_without_committers()) == before
        assert self.repo.git("rev-parse", "HEAD~1^2") == self.repo.git("rev-parse", "main")
        assert self.repo.git("status", "--porcelain") == ""

    def test_a_branch_the_factory_already_signed_is_left_alone_and_a_second_run_changes_nothing(self) -> None:
        self.declare()
        self._factory_branch_a_persons_git_config_signed_as_committer()
        self.ship()
        tip = self.repo.git("rev-parse", "HEAD")

        again = reauthor_human_commits(
            self.repo.path, CommitIdentity.parse(BOT), tip="HEAD", held_tips=self.repo.remote_heads()
        )

        assert not again.rewrote_history
        assert self.repo.git("rev-parse", "HEAD") == tip

    def test_a_commit_a_person_wrote_is_never_rewritten_and_the_refusal_names_it_and_what_to_do(self) -> None:
        self.declare()
        self.repo.commit("by-the-factory", acting_as=BOT, committing_as=ADMIN)
        self.repo.commit("by-colleague")
        self.repo.commit("by-colleague-rebased-by-the-bot", acting_as=PERSON, committing_as=BOT)
        before = self.repo.signatures()
        tip = self.repo.git("rev-parse", "HEAD")

        outcome = self.ship()

        assert not outcome.rewrote_history
        assert "2 commit(s) a person wrote" in outcome.refusal
        assert "A Colleague <colleague@example.test>" in outcome.refusal
        assert "add by-colleague" in outcome.refusal
        assert "have the factory make the change again, or push it from the person's own branch" in outcome.refusal
        assert BOT in outcome.refusal, "the identity every new commit must carry is named"
        assert (self.repo.git("rev-parse", "HEAD"), self.repo.signatures()) == (tip, before)

    def test_a_person_commit_the_remote_already_holds_is_neither_rewritten_nor_refused(self) -> None:
        self.declare()
        self.repo.commit("pushed-by-colleague", acting_as=PERSON)
        self.repo.git("push", "-q", "origin", "topic")
        pushed = self.repo.git("rev-parse", "HEAD")
        self.repo.commit("by-the-factory", acting_as=BOT, committing_as=ADMIN)

        outcome = self.ship()

        assert not outcome.refusal
        assert outcome.count == 1, "only the new commit is re-signed"
        assert self.repo.git("rev-parse", "HEAD~1") == pushed
        assert self.repo.signatures("HEAD~1..HEAD") == [f"add by-the-factory|{BOT}|{BOT}"]

    def test_a_push_that_adds_no_commit_is_neither_rewritten_nor_refused(self) -> None:
        self.declare()
        self.repo.commit("pushed-by-colleague", acting_as=PERSON)
        self.repo.git("push", "-q", "origin", "topic")
        tip = self.repo.git("rev-parse", "HEAD")

        outcome = self.ship()

        assert (outcome.count, outcome.refusal) == (0, "")
        assert self.repo.git("rev-parse", "HEAD") == tip

    def test_an_instance_that_declares_no_identity_rewrites_and_refuses_nothing(self) -> None:
        self._factory_branch_a_persons_git_config_signed_as_committer()
        self.repo.commit("by-colleague")
        tip = self.repo.git("rev-parse", "HEAD")

        outcome = self.ship()

        assert (outcome.rewrote_history, outcome.refusal) == (False, "")
        assert self.repo.git("rev-parse", "HEAD") == tip

    def test_a_branch_that_cannot_be_walked_is_refused_and_never_pushed(self) -> None:
        self.declare()
        self.repo.commit("by-the-factory", acting_as=BOT, committing_as=ADMIN)

        with pytest.raises(FactoryCommitIdentityError, match="could not be read"):
            reauthor_human_commits(self.repo.path, CommitIdentity.parse(BOT), tip="HEAD", held_tips=("0" * 40,))

    def test_the_ship_step_reports_a_declaration_it_cannot_use_as_a_refusal_instead_of_pushing(self) -> None:
        self.declare("just a name")

        assert '"Name <email>"' in self.ship().refusal

    def test_a_store_the_ship_step_cannot_read_refuses_a_persons_commit_instead_of_letting_it_through(self) -> None:
        self.declare()
        self.repo.commit("by-colleague")
        tip = self.repo.git("rev-parse", "HEAD")

        with patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=database_failure()):
            outcome = self.ship()

        assert "could not be read from the database" in outcome.refusal
        assert self.repo.git("rev-parse", "HEAD") == tip

    def test_a_store_read_that_fails_refuses_even_when_a_later_read_would_answer(self) -> None:
        self.repo.commit("by-the-factory", acting_as=BOT, committing_as=ADMIN)
        tip = self.repo.git("rev-parse", "HEAD")

        with patch(
            "teatree.core.push.factory_commit_identity.load_global_rows",
            side_effect=[({}, True), ({SETTING_KEY: BOT}, False)],
        ):
            outcome = self.ship()

        assert "could not be read from the database" in outcome.refusal
        assert self.repo.git("rev-parse", "HEAD") == tip


class TestTheFactoryRewritesTheMessagesOfItsOwnCommitsOnly(FactoryRepoCase):
    _CO_AUTHOR = "Co-Authored-By: Some Model <model@example.test>"

    def _rewrite(self) -> str:
        return rewrite_own_messages(
            self.repo.path, ref="refs/heads/topic", base="origin/main", edit=self._without_banned_lines
        ).refusal

    @staticmethod
    def _without_banned_lines(text: str) -> str:
        return without_banned_lines(text, remote_url="")

    def _kept(self) -> list[str]:
        return self.repo.git("log", "--reverse", "--format=%T|%an <%ae>|%ad", "origin/main..topic").splitlines()

    def test_every_banned_line_goes_and_the_trees_authors_and_dates_stay(self) -> None:
        self.declare()
        self.repo.commit("one", acting_as=BOT, message=f"feat: one\n\nkeep this line\n\n{self._CO_AUTHOR}")
        self.repo.commit("two", acting_as=BOT, message="fix: two")
        kept = self._kept()

        assert self._rewrite() == ""

        messages = self.repo.git("log", "--format=%B", "origin/main..topic")
        assert ("Co-Authored-By" in messages, "keep this line" in messages) == (False, True)
        assert self._kept() == kept
        assert self.repo.git("status", "--porcelain") == ""

    def test_a_range_holding_a_persons_commit_is_never_rewritten(self) -> None:
        self.declare()
        self.repo.commit("by-colleague", acting_as=PERSON, message=f"feat: theirs\n\n{self._CO_AUTHOR}")
        self.repo.commit("by-the-factory", acting_as=BOT)
        tip = self.repo.git("rev-parse", "topic")

        refusal = self._rewrite()

        assert "did not write" in refusal
        assert "colleague@example.test" in refusal
        assert self.repo.git("rev-parse", "topic") == tip

    def test_an_instance_that_declares_no_identity_rewrites_nothing(self) -> None:
        self.repo.commit("one", acting_as=BOT, message=f"feat: one\n\n{self._CO_AUTHOR}")
        tip = self.repo.git("rev-parse", "topic")

        assert "no factory commit identity" in self._rewrite()
        assert self.repo.git("rev-parse", "topic") == tip

    def test_a_declaration_that_does_not_parse_comes_back_as_a_refusal_and_rewrites_nothing(self) -> None:
        self.declare("just a name")
        self.repo.commit("one", acting_as=BOT, message=f"feat: one\n\n{self._CO_AUTHOR}")
        tip = self.repo.git("rev-parse", "topic")

        assert '"Name <email>"' in self._rewrite()
        assert self.repo.git("rev-parse", "topic") == tip

    def test_a_store_that_cannot_be_read_comes_back_as_a_refusal_naming_it_and_rewrites_nothing(self) -> None:
        self.declare()
        self.repo.commit("one", acting_as=BOT, message=f"feat: one\n\n{self._CO_AUTHOR}")
        tip = self.repo.git("rev-parse", "topic")

        for django_ready in (True, False):
            with (
                self.subTest(django_ready=django_ready),
                patch("teatree.core.push.factory_commit_identity.django_is_ready", return_value=django_ready),
                patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=database_failure()),
            ):
                assert "could not be read from the database" in self._rewrite()

        assert self.repo.git("rev-parse", "topic") == tip


class TestTheBootExportsTheStoredIdentityAndReadsNoEnvironmentVariable(TestCase):
    @staticmethod
    def run_main(*arguments: str, environment: dict[str, str] | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, environment or {}), redirect_stdout(out), redirect_stderr(err):
            status = main(list(arguments))
        return status, out.getvalue(), err.getvalue()

    def test_it_exports_the_identity_the_database_stores(self) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)

        status, out, _err = self.run_main("export")

        assert status == 0
        assert "export GIT_AUTHOR_NAME='Factory Bot'" in out
        assert "export GIT_COMMITTER_EMAIL=factory-bot@example.test" in out

    def test_an_environment_variable_neither_overrides_the_stored_value_nor_stands_in_for_it(self) -> None:
        handed = {"T3_FACTORY_COMMIT_IDENTITY": PERSON}

        status, out, _err = self.run_main("export", "--refuse-unset", environment=handed)

        assert (status, out) == (1, "")
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)
        assert "Factory Bot" in self.run_main("export", "--refuse-unset", environment=handed)[1]

    def test_with_nothing_stored_the_worker_stops_naming_the_setting_and_the_forge_account(self) -> None:
        status, out, err = self.run_main("export", "--refuse-unset")

        assert (status, out) == (1, "")
        assert "FATAL" in err
        assert "the factory_commit_identity setting in the database is empty" in err
        assert "the factory's forge account gave none" in err

    def test_with_nothing_stored_any_other_role_warns_and_starts_with_no_identity(self) -> None:
        status, out, err = self.run_main("export")

        assert (status, out) == (0, "")
        assert "WARN" in err
        assert "the factory_commit_identity setting in the database is empty" in err

    def test_only_the_worker_arm_of_the_entrypoint_refuses_an_empty_identity(self) -> None:
        entrypoint = (Path(__file__).parents[3] / ENTRYPOINT).read_text(encoding="utf-8")
        calls = [
            line.strip()
            for line in entrypoint.splitlines()
            if line.strip().startswith("export_commit_identity") and not line.strip().endswith("{")
        ]

        assert calls.count("export_commit_identity --refuse-unset") == 1
        assert "export_commit_identity --refuse-unset\n    exec t3 worker run" in entrypoint
        assert set(calls) == {"export_commit_identity", "export_commit_identity --refuse-unset"}

    def test_an_unknown_argument_is_a_usage_error(self) -> None:
        status, out, err = self.run_main("export", "--refuse")

        assert (status, out) == (2, "")
        assert "usage:" in err

    def test_it_exports_the_value_that_one_read_returned_and_reads_no_second_time(self) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)

        with patch.object(
            ConfigSetting.objects, "overrides_for_scope", wraps=ConfigSetting.objects.overrides_for_scope
        ) as read:
            status, out, _err = self.run_main("export")

        assert (status, "export GIT_AUTHOR_NAME='Factory Bot'" in out) == (0, True)
        read.assert_called_once_with("")

    def test_it_sets_django_up_before_it_reads_and_a_database_that_cannot_be_read_stops_the_boot(self) -> None:
        locked = database_failure()
        with (
            patch("teatree.core.push.factory_commit_identity.ensure_django") as setup,
            patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=locked),
            pytest.raises(FactoryCommitIdentityError, match="could not be read from the database"),
        ):
            self.run_main("export")

        setup.assert_called_once_with()


NOREPLY = "Factory Bot <1+factory-bot@users.noreply.github.com>"
GITHUB = "https://github.com/example-owner/example-repo.git"
GITHUB_SSH = "git@github.com:example-owner/example-repo.git"
GITLAB = "https://gitlab.com/example-group/example-repo.git"
PROBED = ["github:github.com/example-owner/example-repo"]


class TestAPublicGithubPushPublishesNoAddress(FactoryRepoCase):
    def ship(self, destination: str, *, author: str, proven_private: bool = False) -> tuple[str, list[str]]:
        self.repo.commit("work", acting_as=author)
        probed: list[str] = []

        def visibility(target: str, forge: str) -> bool:
            probed.append(f"{forge}:{target}")
            return not proven_private

        with patch("teatree.core.gates.privacy_gate.target_is_public", visibility):
            outcome = ship_as_factory(
                self.repo.path, tip="HEAD", held_tips=self.repo.remote_heads(), destination=destination
            )
        return outcome.refusal, probed

    def test_each_destination_refuses_only_a_published_address_on_a_github_repository_not_proven_private(self) -> None:
        cases = [
            (GITHUB, PERSON, False, "users.noreply.github.com", PROBED),
            (GITHUB_SSH, PERSON, False, "users.noreply.github.com", PROBED),
            (GITHUB, NOREPLY, False, "", PROBED),
            (GITHUB, PERSON, True, "", PROBED),
            (GITLAB, PERSON, False, "", []),
            ("", NOREPLY, False, "destination of the push", []),
        ]
        for destination, author, proven_private, refused, probed in cases:
            with self.subTest(destination=destination, author=author, proven_private=proven_private):
                self.setUp()
                refusal, asked = self.ship(destination, author=author, proven_private=proven_private)

                assert (refused in refusal) if refused else not refusal
                assert asked == probed
                assert "colleague@example.test" not in refusal

    def test_the_destination_the_push_names_is_judged_not_the_origin_remote(self) -> None:
        self.repo.git("remote", "add", "public", GITHUB)

        refusal, asked = self.ship(self.repo.git("remote", "get-url", "--push", "public"), author=PERSON)

        assert "users.noreply.github.com" in refusal
        assert asked == PROBED
