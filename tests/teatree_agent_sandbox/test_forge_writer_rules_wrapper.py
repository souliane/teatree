"""Through the privileged git wrapper, a push to a ruled repository is refused by name and the remote stays byte-identical."""

import ast
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import pytest

from teatree.agent_sandbox import git_guard, git_guard_deployment
from teatree.agent_sandbox.git_guard_deployment import (
    HELPER_SETTINGS,
    DeploymentUnreadableError,
    GuardDeployment,
    container_helper_settings,
)
from teatree.deploy_layout import ENTRYPOINT
from teatree.forge_writer.rules import git_commands
from teatree.hooks import push_proof
from teatree.hooks.push_options import CI_SKIP_OPTION
from tests._forge_rules_git_kit import (
    CI_FILE,
    FACTORY_URL,
    REAL_GIT,
    RULED_URL,
    SRC,
    UNREADABLE,
    Forge,
    build_forge,
    forge_api_base,
    guard_command,
)

FACTORY_BRANCH = "refs/heads/factory/7-fix-x"
EX_UNAVAILABLE = 127
NO_NETWORK = {"GIT_ALLOW_PROTOCOL": "file"}


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    return build_forge(tmp_path)


def _refused(forge: Forge, *arguments: str, named: str) -> None:
    before = forge.remote_state()

    done = forge.guarded("push", *arguments)

    assert done.returncode != 0
    assert named in done.stderr
    assert forge.remote_state() == before


def _lands(forge: Forge, *arguments: str) -> None:
    before = forge.remote_state()

    done = forge.guarded("push", *arguments)

    assert done.returncode == 0, done.stderr
    assert forge.remote_state() != before


def _prove(forge: Forge, *, ref: str = FACTORY_BRANCH, ci_skip: bool = False, home: Path | None = None) -> None:
    push_proof.mint(home or forge.home, ref=ref, sha=forge.git("rev-parse", "HEAD"), ci_skip=ci_skip)


def _lands_and_says(forge: Forge, *arguments: str, named: str) -> None:
    """A raw push of a CI definition change is refused with the way out; the same push with the proof of ``t3 push`` lands."""
    before = forge.remote_state()

    raw = forge.guarded("push", *arguments)

    assert raw.returncode != 0
    assert named in raw.stderr
    assert "goes through `t3 push`" in raw.stderr
    assert forge.remote_state() == before
    _prove(forge)
    through_t3 = forge.guarded("push", *arguments)
    assert through_t3.returncode == 0, through_t3.stderr
    assert named in through_t3.stderr
    assert forge.remote_state() != before


class TestADryRunThatFailsIsRetriedThroughTheGuard:
    @pytest.mark.parametrize(
        ("first_answer", "said"),
        [
            (
                subprocess.CompletedProcess([], 128, b"", b"fatal: unable to access: Could not resolve host\n"),
                "Could not resolve host",
            ),
            (TimeoutError(), "timed out after 60s"),
        ],
        ids=["git failed", "git timed out"],
    )
    def test_the_second_dry_run_lets_the_push_through_and_stderr_keeps_the_failure_and_git_s_message(
        self,
        forge: Forge,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        first_answer: subprocess.CompletedProcess[bytes] | TimeoutError,
        said: str,
    ) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        real_run, dry_runs = git_guard._run, []

        def flaky(real: str, options: list[str], *command: str, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "--dry-run" in command and not dry_runs:
                dry_runs.append(command)
                if isinstance(first_answer, TimeoutError):
                    raise first_answer
                return first_answer
            return real_run(real, options, *command, **kwargs)

        monkeypatch.setattr(git_guard, "_run", flaky)
        monkeypatch.chdir(forge.clone)

        command, _env = git_guard.guarded_command(
            ["push", "origin", f"HEAD:{FACTORY_BRANCH}"],
            forge.env,
            deployment=forge.deployment(),
        )

        written = capsys.readouterr().err
        assert "push" in command
        assert "git: the dry run of this push failed with exit" in written
        assert said in written
        assert all(line.startswith("git: ") for line in written.splitlines())


class TestWhatLands:
    def test_a_source_only_range_lands_on_a_factory_branch(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

        assert "factory/7-fix-x" in forge.remote_state()

    def test_a_fast_forward_of_an_existing_factory_branch_lands(self, forge: Forge) -> None:
        forge.checkout_new("keep")
        forge.commit("src/c.py", "c = 3\n")

        _lands(forge, "origin", "HEAD:refs/heads/factory/9-keep")

    def test_a_file_that_only_looks_like_a_ci_file_in_a_subdirectory_lands(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit(f"docs/{CI_FILE}", "not included by anything\n")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_the_same_ci_file_change_pushed_to_a_factory_repository_is_not_refused(self, tmp_path: Path) -> None:
        factory = build_forge(tmp_path, FACTORY_URL)
        factory.commit(CI_FILE, "stages: [build, test]\n")

        _lands(factory, "origin", "HEAD:refs/heads/master")

    def test_a_force_push_of_a_factory_repositorys_work_branch_is_not_refused(self, tmp_path: Path) -> None:
        factory = build_forge(tmp_path, FACTORY_URL)
        factory.checkout_new("work")
        factory.commit("src/y.py", "y = 1\n")
        factory.git("push", "-q", "origin", "work")
        factory.git("reset", "-q", "--hard", "HEAD~1")
        factory.commit("src/z.py", "z = 1\n")

        _lands(factory, "--force", "origin", "work")

    def test_a_force_push_of_a_factory_repositorys_default_branch_is_refused(self, tmp_path: Path) -> None:
        factory = build_forge(tmp_path, FACTORY_URL)
        factory.git("reset", "-q", "--hard", "HEAD~1")
        factory.commit("src/z.py", "z = 1\n")

        _refused(factory, "--force", "origin", "master", named="is a default branch")


class TestOnlyAPushThatT3PushVettedHasTheProof:
    @pytest.fixture(autouse=True)
    def _a_ci_change(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit(CI_FILE, "stages: [deploy]\n")
        forge.git("config", "receive.advertisePushOptions", "true", cwd=forge.remote)

    @staticmethod
    def _refused(forge: Forge, *words: str, extra_env: dict[str, str] | None = None) -> None:
        before = forge.remote_state()

        done = forge.guarded("push", *words, "origin", f"HEAD:{FACTORY_BRANCH}", extra_env=extra_env)

        assert done.returncode != 0
        assert "goes through `t3 push`" in done.stderr
        assert forge.remote_state() == before

    def test_a_variable_set_by_hand_vets_nothing(self, forge: Forge) -> None:
        self._refused(forge, extra_env={"T3_PUSH_FLOW": "1", "T3_PUSH_PROOF": "1"})

    def test_a_proof_planted_where_the_caller_chooses_is_never_read(self, forge: Forge, tmp_path: Path) -> None:
        chosen = tmp_path / "chosen"
        chosen.mkdir()
        _prove(forge, home=chosen)
        _prove(forge, home=forge.clone)

        self._refused(forge, extra_env={"HOME": str(chosen), "TMPDIR": str(chosen)})

    def test_a_proof_serves_one_push(self, forge: Forge) -> None:
        _prove(forge)
        assert forge.guarded("push", "origin", f"HEAD:{FACTORY_BRANCH}").returncode == 0
        forge.git("update-ref", "-d", FACTORY_BRANCH, cwd=forge.remote)

        self._refused(forge)

    def test_a_proof_for_a_push_without_a_pipeline_serves_no_push_that_has_one(self, forge: Forge) -> None:
        _prove(forge, ci_skip=True)

        self._refused(forge)

        landed = forge.guarded("push", CI_SKIP_OPTION, "origin", f"HEAD:{FACTORY_BRANCH}")
        assert landed.returncode == 0, landed.stderr

    def test_a_proof_belongs_to_one_commit(self, forge: Forge) -> None:
        _prove(forge)
        forge.commit("src/b.py", "b = 2\n")

        self._refused(forge)

    def test_an_expired_proof_and_one_others_could_write_serve_nothing(self, forge: Forge) -> None:
        _prove(forge)
        [proof] = (forge.home / push_proof.PROOF_DIRECTORY).iterdir()
        old = proof.stat().st_mtime - push_proof.PROOF_LIFETIME_SECONDS - 1
        os.utime(proof, (old, old))
        self._refused(forge)

        _prove(forge)
        proof.chmod(0o666)
        self._refused(forge)


class TestACiFileInTheRange:
    def test_a_commit_that_changes_the_pipeline_file_is_lands_and_says(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit(CI_FILE, "stages: [deploy]\n")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_a_change_reverted_later_in_the_same_range_still_counts(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit(CI_FILE, "stages: [deploy]\n")
        forge.commit(CI_FILE, "stages: [build]\n", "revert")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_a_rename_away_from_the_pipeline_file_counts(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.git("mv", CI_FILE, "ci.yml")
        forge.git("commit", "-q", "-m", "rename")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_a_copy_of_the_pipeline_file_to_another_name_counts_though_the_source_is_untouched(
        self, forge: Forge
    ) -> None:
        forge.checkout_new("work")
        forge.commit("ci-copy.yml", (forge.clone / CI_FILE).read_text(encoding="utf-8"), "copy")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_a_copy_of_a_file_nothing_protects_lands(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/a_copy.py", (forge.clone / "src/a.py").read_text(encoding="utf-8"), "copy")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_replace_ref_does_not_change_what_the_range_is_read_as(self, forge: Forge) -> None:
        forge.checkout_new("work")
        changed = forge.commit(CI_FILE, "stages: [deploy]\n")
        unchanged = forge.git("commit-tree", "HEAD~1^{tree}", "-p", "HEAD~1", "-m", "same tree as the parent")
        forge.git("replace", changed, unchanged)

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_a_merge_commit_that_alone_changes_the_pipeline_file_is_caught_by_the_net_diff(self, forge: Forge) -> None:
        forge.checkout_new("side")
        forge.commit("src/side.py", "s = 1\n")
        forge.checkout_new("work", "master")
        forge.commit("src/work.py", "w = 1\n")
        forge.git("merge", "--no-ff", "--no-commit", "side")
        (forge.clone / CI_FILE).write_text("stages: [deploy]\n", encoding="utf-8")
        forge.git("add", "-A")
        forge.git("commit", "-q", "-m", "merge")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named=CI_FILE)

    def test_commits_merged_in_from_the_default_branch_are_not_part_of_the_range(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.git("checkout", "-q", "master")
        forge.commit(CI_FILE, "stages: [build, test]\n", "default moves")
        forge.git("push", "-q", "origin", "master")
        forge.git("checkout", "-q", "work")
        forge.commit("src/work.py", "w = 1\n")
        forge.git("merge", "-q", "--no-edit", "master")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_default_branch_tip_this_clone_does_not_hold_is_fetched_before_the_range_is_read(
        self, forge: Forge
    ) -> None:
        forge.checkout_new("work")
        forge.commit("src/work.py", "w = 1\n")
        other = forge.root / "other"
        forge.git("clone", "-q", str(forge.remote), str(other), cwd=forge.root)
        forge.git("commit", "-q", "--allow-empty", "-m", "moves on", cwd=other)
        forge.git("push", "-q", "origin", "master", cwd=other)
        moved = forge.git("rev-parse", "HEAD", cwd=other)

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")
        assert forge.git("cat-file", "-t", moved) == "commit"

    def test_a_ci_commit_of_the_branch_the_default_branch_also_made_is_no_change_once_merged(
        self, forge: Forge
    ) -> None:
        forge.checkout_new("work")
        forge.commit(CI_FILE, "stages: [build, test]\n", "the default branch's fix, made again on the branch")
        forge.commit("src/work.py", "w = 1\n")
        forge.git("checkout", "-q", "master")
        forge.commit(CI_FILE, "stages: [build, test]\n", "the default branch's own fix")
        forge.git("push", "-q", "origin", "master")
        forge.git("checkout", "-q", "work")
        forge.git("merge", "-q", "--no-edit", "master")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_ci_change_the_default_branch_already_holds_is_not_the_branchs_before_the_merge_either(
        self, forge: Forge
    ) -> None:
        lines = ["stages: [build]", "sonar: old", "a: 1", "b: 2", "c: 3", "d: 4"]
        forge.commit(CI_FILE, "\n".join(lines) + "\n", "a longer pipeline")
        forge.git("push", "-q", "origin", "master")
        forge.checkout_new("work")
        fixed = [line.replace("sonar: old", "sonar: new") for line in lines]
        forge.git("checkout", "-q", "master")
        forge.commit(CI_FILE, "\n".join(fixed) + "\n", "the default branch's own fix")
        forge.commit(CI_FILE, "\n".join([*fixed[:-1], "d: 5"]) + "\n", "the default branch moves on")
        forge.git("push", "-q", "origin", "master")
        forge.git("checkout", "-q", "work")
        forge.commit(CI_FILE, "\n".join(fixed) + "\n", "the default branch's fix, made again")
        forge.commit("src/work.py", "w = 1\n")

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")


class TestTheOnePushOptionAPushMayCarry:
    def test_the_option_that_starts_no_pipeline_lands_and_reaches_the_remote_as_a_push_option(
        self, forge: Forge
    ) -> None:
        seen = forge.root / "options.txt"
        hook = forge.remote / "hooks" / "pre-receive"
        hook.write_text(f'#!/bin/sh\necho "$GIT_PUSH_OPTION_COUNT:$GIT_PUSH_OPTION_0" > {seen}\n', encoding="utf-8")
        hook.chmod(0o755)
        forge.git("config", "receive.advertisePushOptions", "true", cwd=forge.remote)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _lands(forge, CI_SKIP_OPTION, "origin", f"HEAD:{FACTORY_BRANCH}")

        assert seen.read_text(encoding="utf-8").strip() == "1:ci.skip"

    @pytest.mark.parametrize(
        "option", ["--push-option=ci.skip=1", "--push-option=merge_request.merge_when_pipeline_succeeds"]
    )
    def test_any_other_push_option_is_still_refused(self, forge: Forge, option: str) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _refused(forge, option, "origin", f"HEAD:{FACTORY_BRANCH}", named="push option")


class TestTheRefs:
    @pytest.mark.parametrize("ref", ["refs/heads/master", "refs/heads/master-v1", "refs/heads/7-fix-x", "refs/tags/v1"])
    def test_a_ref_that_is_not_under_factory_is_refused(self, forge: Forge, ref: str) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        forge.git("tag", "v1")

        _refused(forge, "origin", f"HEAD:{ref}", named=ref)

    def test_the_bare_prefix_with_no_name_is_not_a_ref_git_will_name_so_it_is_refused(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _refused(forge, "origin", "HEAD:refs/heads/factory/", named="dry run of this push failed")


class TestForceAndDelete:
    @pytest.fixture(autouse=True)
    def diverged(self, forge: Forge) -> None:
        forge.checkout_new("moved")
        forge.commit("src/moved.py", "m = 1\n")
        forge.git("push", "-q", "origin", "moved:refs/heads/factory/9-keep")
        forge.checkout_new("work")
        forge.commit("src/diverged.py", "d = 1\n")

    @pytest.mark.parametrize(
        ("arguments", "named"),
        [
            (["--force", "origin", "HEAD:refs/heads/factory/9-keep"], "--force"),
            (["-f", "origin", "HEAD:refs/heads/factory/9-keep"], "-f"),
            (["--force-with-lease", "origin", "HEAD:refs/heads/factory/9-keep"], "--force-with-lease"),
            (["--force-if-includes", "origin", "HEAD:refs/heads/factory/9-keep"], "--force-if-includes"),
            (["origin", "+HEAD:refs/heads/factory/9-keep"], "starts with +"),
            (["--delete", "origin", "factory/9-keep"], "--delete"),
            (["-d", "origin", "factory/9-keep"], "-d"),
            (["origin", ":refs/heads/factory/9-keep"], "empty source"),
            (["--delete", "origin", "v0"], "--delete"),
            (["--mirror", "origin"], "--mirror"),
            (["--all", "origin"], "--all"),
            (["--prune", "origin", "HEAD:refs/heads/factory/7-x"], "--prune"),
            (["--tags", "origin"], "--tags"),
            (["-o", "merge_request.auto_merge", "origin", "HEAD:refs/heads/factory/7-x"], "push option"),
            (
                ["--push-option=merge_request.merge_when_pipeline_succeeds", "origin", "HEAD:refs/heads/factory/7-x"],
                "push option",
            ),
        ],
    )
    def test_each_spelling_is_refused_and_the_remote_is_untouched(
        self, forge: Forge, arguments: list[str], named: str
    ) -> None:
        _refused(forge, *arguments, named=named)

    def test_an_update_that_git_itself_reports_as_forced_is_refused_though_no_argument_says_so(
        self, forge: Forge
    ) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write('[remote "origin"]\n\tpush = +HEAD:refs/heads/factory/9-keep\n')

        _refused(forge, "origin", named="forced update")


class TestNothingRunsBeforeTheArgumentsAreVetted:
    def test_a_receive_pack_program_is_refused_before_the_dry_run_could_start_it(
        self, forge: Forge, tmp_path: Path
    ) -> None:
        canary = tmp_path / "ran"
        program = tmp_path / "receive-pack.sh"
        program.write_text(f'#!/bin/sh\ntouch {canary}\nexec git receive-pack "$@"\n', encoding="utf-8")
        program.chmod(0o755)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        forge.git("push", "--dry-run", f"--receive-pack={program}", "origin", f"HEAD:{FACTORY_BRANCH}")
        assert canary.exists()
        canary.unlink()

        _refused(forge, f"--receive-pack={program}", "origin", f"HEAD:{FACTORY_BRANCH}", named="--receive-pack")

        assert not canary.exists()


class TestWhereTheDestinationIsRuled:
    def test_the_configured_url_counts_though_git_pushes_to_a_local_path(self, forge: Forge) -> None:
        pushed_to = forge.git("remote", "get-url", "origin")

        assert pushed_to == str(forge.remote)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        _refused(forge, "origin", "HEAD:refs/heads/master", named="refs/heads/master")

    def test_a_remote_named_by_url_on_the_command_line_counts(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _refused(
            forge,
            "https://gitlab.com/example-group/example-product.git",
            "HEAD:refs/heads/master",
            named="refs/heads/master",
        )

    def test_a_push_to_a_path_nothing_names_as_ruled_is_not_vetted(self, forge: Forge, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere.git"
        subprocess.run(["git", "init", "-q", "--bare", str(elsewhere)], check=True)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        done = forge.guarded("push", str(elsewhere), "HEAD:refs/heads/anything")

        assert done.returncode == 0, done.stderr


class TestWhatTheCommandLineAndTheConfigurationCanHide:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    @pytest.fixture
    def elsewhere(self, forge: Forge, tmp_path: Path) -> Path:
        bare = tmp_path / "elsewhere.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        forge.git("remote", "set-url", "origin", str(bare))
        return bare

    @pytest.mark.usefixtures("elsewhere")
    def test_a_pushurl_given_with_dash_c_is_still_the_ruled_destination(self, forge: Forge) -> None:
        before = forge.remote_state()

        done = forge.guarded("-c", f"remote.origin.pushurl={RULED_URL}", "push", "origin", "HEAD:refs/heads/master")

        assert done.returncode != 0
        assert "refs/heads/master" in done.stderr
        assert forge.remote_state() == before

    @pytest.mark.usefixtures("elsewhere")
    def test_a_destination_given_as_dash_dash_repo_is_the_ruled_destination(self, forge: Forge) -> None:
        before = forge.remote_state()
        forge.git("remote", "add", "product", RULED_URL)

        done = forge.guarded("push", "--repo=product")

        assert done.returncode == EX_UNAVAILABLE
        assert done.stderr.startswith("git: example-group/example-product: ")
        assert forge.remote_state() == before

    def test_a_positional_destination_takes_precedence_over_dash_dash_repo(self, forge: Forge) -> None:
        project = "example-team/unlisted"
        forge.git("remote", "add", "elsewhere", f"https://gitlab.com/{project}.git")

        _refused(
            forge, f"--repo={RULED_URL}", "elsewhere", FACTORY_BRANCH, named=f"push_branch is refused on {project}"
        )

    @pytest.mark.usefixtures("elsewhere")
    def test_a_default_remote_chosen_with_dash_c_is_still_the_ruled_destination(self, forge: Forge) -> None:
        forge.git("remote", "add", "ruled", RULED_URL)
        before = forge.remote_state()

        done = forge.guarded("-c", "remote.pushDefault=ruled", "-c", "push.default=current", "push")

        assert done.returncode != 0
        assert "refs/heads/work" in done.stderr
        assert forge.remote_state() == before

    def test_an_alias_from_the_configuration_that_expands_to_push_cannot_be_vetted_and_is_refused(
        self, forge: Forge
    ) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write("[alias]\n\tpp = push\n\tpush-all = pp\n")
        before = forge.remote_state()

        for name in ("pp", "push-all"):
            done = forge.guarded(name, "origin", "HEAD:refs/heads/master")

            assert done.returncode != 0
            assert "alias" in done.stderr
        assert forge.remote_state() == before

    def test_an_alias_that_is_not_a_push_still_runs(self, forge: Forge) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write("[alias]\n\tst = status\n")

        assert forge.guarded("st").returncode == 0


class TestGlobalOptionsAreParsedBeforeTheSubcommandIsNamed:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    @pytest.mark.parametrize(
        "prefix",
        [
            ["--namespace", "n"],
            ["--namespace=n"],
            ["--git-dir=.git"],
            ["--work-tree", "."],
            ["--config-env=user.name=GIT_AUTHOR_NAME"],
            ["--config-env", "user.name=GIT_AUTHOR_NAME"],
            ["-c", "user.name=x"],
            ["-C", "."],
            # flags the image's git runs; a newer git's flags are parsed in test_forge_writer_rules_git_options
            ["--no-pager", "--no-optional-locks", "-P"],
        ],
    )
    def test_a_push_to_master_is_refused_under_every_global_option_in_front_of_it(
        self, forge: Forge, prefix: list[str]
    ) -> None:
        before = forge.remote_state()

        done = forge.guarded(*prefix, "push", "origin", "HEAD:refs/heads/master")

        assert done.returncode != 0
        assert "refs/heads/master" in done.stderr
        assert forge.remote_state() == before

    def test_a_delete_is_refused_behind_a_global_option(self, forge: Forge) -> None:
        before = forge.remote_state()

        done = forge.guarded("-c", "user.name=x", "push", "origin", "--delete", "factory/9-keep")

        assert done.returncode != 0
        assert "--delete" in done.stderr
        assert forge.remote_state() == before

    @pytest.mark.parametrize("prefix", [["--attr-source", "HEAD"], ["--attr-source=HEAD"], ["--attr-source="]])
    def test_the_attribute_source_option_is_refused_in_both_its_forms(self, forge: Forge, prefix: list[str]) -> None:
        before = forge.remote_state()

        done = forge.guarded(*prefix, "push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == EX_UNAVAILABLE
        assert done.stderr.startswith("git: --attr-source")
        assert forge.remote_state() == before

    @pytest.mark.parametrize("unknown", ["--frobnicate", "--attr-source-2", "-Z", "--"])
    def test_a_global_option_the_guard_does_not_know_is_refused_whatever_follows(
        self, forge: Forge, unknown: str
    ) -> None:
        before = forge.remote_state()

        done = forge.guarded(unknown, "push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == EX_UNAVAILABLE
        assert done.stderr.startswith(f"git: {unknown} ")
        assert forge.remote_state() == before

    def test_a_global_option_that_is_missing_its_value_is_refused(self, forge: Forge) -> None:
        done = forge.guarded("--attr-source")

        assert done.returncode == EX_UNAVAILABLE
        assert done.stderr.startswith("git: --attr-source ")


class TestAnAliasThatCarriesGlobalOptionsAndExpandsToPush:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    def _aliases(self, forge: Forge, *lines: str) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write("[alias]\n" + "".join(f"\t{line}\n" for line in lines))

    def _refused_as_a_push(self, forge: Forge, name: str, **env: str) -> None:
        before = forge.remote_state()

        done = forge.guarded("--no-pager", name, "--force", "origin", "HEAD:refs/heads/master", extra_env=env)

        assert done.returncode == EX_UNAVAILABLE
        assert "alias that expands to a push" in done.stderr
        assert forge.remote_state() == before

    @pytest.mark.parametrize("value", ["-c a.b=c push", "-C . push", "--attr-source HEAD push"])
    def test_a_global_option_in_front_of_push_does_not_hide_it(self, forge: Forge, value: str) -> None:
        self._aliases(forge, f"pf = {value}")

        self._refused_as_a_push(forge, "pf")

    def test_an_alias_set_through_the_environment_is_not_seen_by_git(self, forge: Forge) -> None:
        before = forge.remote_state()
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "alias.pf", "GIT_CONFIG_VALUE_0": "-c a.b=c push"}

        done = forge.guarded("pf", "--force", "origin", "HEAD:refs/heads/master", extra_env=env)

        assert done.returncode != 0
        assert "git pf is not a command the guard lets a role run" in done.stderr
        assert forge.remote_state() == before

    def test_a_chain_of_aliases_each_carrying_options_is_followed(self, forge: Forge) -> None:
        self._aliases(forge, "pa = -C . pb", "pb = -c x.y=z pc", "pc = --attr-source HEAD push")

        self._refused_as_a_push(forge, "pa")

    def test_a_chain_longer_than_the_depth_limit_is_refused_because_it_cannot_be_followed(self, forge: Forge) -> None:
        self._aliases(forge, *(f"a{n} = a{n + 1}" for n in range(1, 9)), "a9 = push")

        self._refused_as_a_push(forge, "a1")

    def test_an_alias_that_defines_another_alias_on_its_own_command_line_is_refused(self, forge: Forge) -> None:
        self._aliases(forge, "pf = -c alias.q=push q")

        self._refused_as_a_push(forge, "pf")

    @pytest.mark.parametrize("value", ["!git push", "!echo hi", "! git push", "!sh -c 'git push \"$@\"' --"])
    def test_a_shell_alias_from_the_configuration_cannot_be_vetted_and_is_refused(
        self, forge: Forge, value: str
    ) -> None:
        self._aliases(forge, f"sh = {value}")

        self._refused_as_a_push(forge, "sh")

    def test_a_shell_alias_set_through_the_environment_never_runs(self, forge: Forge, tmp_path: Path) -> None:
        canary = tmp_path / "ran"
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "alias.sh", "GIT_CONFIG_VALUE_0": f"!touch {canary}"}

        done = forge.guarded("sh", extra_env=env)

        assert done.returncode != 0
        assert not canary.exists()

    def test_a_shell_alias_set_with_dash_c_is_refused(self, forge: Forge) -> None:
        before = forge.remote_state()

        done = forge.guarded("-c", "alias.sh=!echo hi", "sh", "origin")

        assert done.returncode == EX_UNAVAILABLE
        assert "alias that expands to a push" in done.stderr
        assert forge.remote_state() == before

    def test_a_shell_alias_set_with_config_env_is_refused(self, forge: Forge) -> None:
        done = forge.guarded("--config-env=alias.sh=SHELL_ALIAS", "sh", "origin", extra_env={"SHELL_ALIAS": "!echo hi"})

        assert done.returncode == EX_UNAVAILABLE
        assert "alias that expands to a push" in done.stderr

    def test_an_alias_chain_that_ends_in_a_shell_alias_is_refused(self, forge: Forge) -> None:
        self._aliases(forge, "pa = pb", "pb = !echo hi")

        self._refused_as_a_push(forge, "pa")

    def test_an_alias_without_global_options_that_does_not_reach_a_push_still_runs(self, forge: Forge) -> None:
        self._aliases(forge, "st = status -s")

        assert forge.guarded("st").returncode == 0

    def test_an_alias_that_carries_configuration_of_its_own_is_refused(self, forge: Forge) -> None:
        self._aliases(forge, "st = -c core.hooksPath=/tmp/hooks status")

        self._refused_as_a_push(forge, "st")


class TestPushOptionsTheCommandLineDoesNotShow:
    PUSH_OPTION = "merge_request.auto_merge"

    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    def _refused_for_the_option(self, forge: Forge, *arguments: str, extra_env: dict[str, str] | None = None) -> None:
        before = forge.remote_state()

        done = forge.guarded(*arguments, "push", "origin", f"HEAD:{FACTORY_BRANCH}", extra_env=extra_env)

        assert done.returncode == EX_UNAVAILABLE
        assert "push.pushOption" in done.stderr
        assert forge.remote_state() == before

    @pytest.mark.parametrize("option", [PUSH_OPTION, "merge_request.merge_when_pipeline_succeeds"])
    def test_an_option_set_with_dash_c_is_refused(self, forge: Forge, option: str) -> None:
        self._refused_for_the_option(forge, "-c", f"push.pushOption={option}")

    def test_an_option_in_the_global_configuration_is_refused(self, forge: Forge) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f"[push]\n\tpushOption = {self.PUSH_OPTION}\n")

        self._refused_for_the_option(forge)

    def test_an_option_set_through_the_environment_is_not_passed_on_to_git(self, forge: Forge) -> None:
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "push.pushOption",
            "GIT_CONFIG_VALUE_0": self.PUSH_OPTION,
        }

        done = forge.guarded("push", "origin", f"HEAD:{FACTORY_BRANCH}", extra_env=env)

        assert done.returncode == 0, done.stderr
        assert "factory/7-fix-x" in forge.remote_state()

    def test_the_empty_value_alone_is_let_through_because_it_can_only_clear_options(self, forge: Forge) -> None:
        done = forge.guarded("-c", "push.pushOption=", "push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == 0, done.stderr
        assert "factory/7-fix-x" in forge.remote_state()

    @pytest.mark.parametrize("order", [("", PUSH_OPTION), (PUSH_OPTION, "")])
    def test_an_option_beside_the_empty_value_is_refused(self, forge: Forge, order: tuple[str, str]) -> None:
        settings = [word for value in order for word in ("-c", f"push.pushOption={value}")]

        self._refused_for_the_option(forge, *settings)


class TestWhereASlotCanPointTheDestinationAtARuledRepository:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge, tmp_path: Path) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        bare = tmp_path / "elsewhere.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        forge.git("remote", "set-url", "origin", str(bare))

    def _refused_as_ruled(self, forge: Forge, *arguments: str) -> None:
        done = forge.guarded(*arguments, extra_env=NO_NETWORK)

        assert done.returncode == EX_UNAVAILABLE
        assert "git: example-group/example-product: " in done.stderr

    def test_a_push_url_rewrite_by_pushinsteadof_is_the_ruled_destination(self, forge: Forge) -> None:
        forge.git("remote", "set-url", "origin", "https://example.test/x.git")
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[url "{RULED_URL}"]\n\tpushInsteadOf = https://example.test/x.git\n')

        self._refused_as_ruled(forge, "push", "--force", "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_push_url_that_only_insteadof_rewrites_is_the_ruled_destination(self, forge: Forge) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[url "{RULED_URL}"]\n\tinsteadOf = https://example.test/y.git\n')

        self._refused_as_ruled(
            forge, "-c", "remote.origin.pushurl=https://example.test/y.git", "push", "--force", "origin", FACTORY_BRANCH
        )

    def test_the_push_remote_of_the_current_branch_is_the_ruled_destination(self, forge: Forge) -> None:
        forge.git("remote", "add", "ruled", RULED_URL)

        done = forge.guarded("-c", "branch.work.pushRemote=ruled", "-c", "push.default=current", "push")

        assert done.returncode == EX_UNAVAILABLE
        assert "refs/heads/work" in done.stderr


class TestWhereGitLooksForItsSubcommandsIsNotChosenByTheCaller:
    def test_an_exec_path_with_a_value_is_refused(self, forge: Forge, tmp_path: Path) -> None:
        done = forge.guarded(f"--exec-path={tmp_path}", "status")

        assert done.returncode == EX_UNAVAILABLE
        assert done.stderr.startswith(f"git: --exec-path={tmp_path} ")

    def test_the_bare_option_that_only_prints_the_path_is_allowed(self, forge: Forge) -> None:
        done = forge.guarded("--exec-path")

        assert done.returncode == 0
        assert done.stdout.strip()

    def test_a_subcommand_directory_named_by_the_environment_is_not_searched(
        self, forge: Forge, tmp_path: Path
    ) -> None:
        canary = tmp_path / "ran"
        program = tmp_path / "bin" / "git-planted"
        program.parent.mkdir()
        program.write_text(f"#!/bin/sh\ntouch {canary}\n", encoding="utf-8")
        program.chmod(0o755)

        done = forge.guarded("planted", extra_env={"GIT_EXEC_PATH": str(program.parent)})

        assert done.returncode != 0
        assert not canary.exists()


class TestOnePushWithMoreThanOneRuledDestination:
    CLIENT_URL = "https://gitlab.com/example-group/example-client.git"

    @pytest.fixture(autouse=True)
    def work(self, forge: Forge, tmp_path: Path) -> None:
        forge.checkout_new("work")
        forge.commit("ci/common.yml", "stages: [deploy]\n")
        client = tmp_path / "client.git"
        subprocess.run(["git", "init", "-q", "-b", "master", "--bare", str(client)], check=True)
        forge.git("push", "-q", str(client), "master:master")
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[url "{client}"]\n\tinsteadOf = {self.CLIENT_URL}\n')
            config.write(f'[remote "origin"]\n\tpushurl = {RULED_URL}\n\tpushurl = {self.CLIENT_URL}\n')
        self.client = client

    def test_a_push_url_list_naming_two_ruled_repositories_is_refused_and_neither_remote_changes(
        self, forge: Forge
    ) -> None:
        before = forge.remote_state(), forge.git("for-each-ref", cwd=self.client)

        done = forge.guarded("push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == EX_UNAVAILABLE
        assert "more than one URL" in done.stderr
        assert (forge.remote_state(), forge.git("for-each-ref", cwd=self.client)) == before


class TestTheDefaultRemoteOfABranch:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge, tmp_path: Path) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        bare = tmp_path / "elsewhere.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        forge.git("remote", "add", "elsewhere", str(bare))
        forge.git("remote", "add", "ruled", RULED_URL)

    def test_a_branch_push_remote_wins_over_the_push_default_of_the_repository(self, forge: Forge) -> None:
        before = forge.remote_state()

        done = forge.guarded(
            "-c",
            "remote.pushDefault=elsewhere",
            "-c",
            "branch.work.pushRemote=ruled",
            "-c",
            "push.default=current",
            "push",
        )

        assert done.returncode == EX_UNAVAILABLE
        assert "refs/heads/work" in done.stderr
        assert forge.remote_state() == before


DROPPED_VARIABLES = (
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES",
    "GCONV_PATH",
    "LOCPATH",
    "NLSPATH",
    "HOSTALIASES",
    "RESOLV_HOST_CONF",
    "MALLOC_CONF",
    "MALLOC_PERTURB_",
    "EDITOR",
    "PAGER",
    "SSH_ASKPASS",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_ASKPASS",
    "GIT_PROXY_COMMAND",
    "GIT_EXTERNAL_DIFF",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_CONFIG_PARAMETERS",
    "HTTPS_PROXY",
    "AN_UNKNOWN_VARIABLE",
)
KEPT_VARIABLES = {
    "LANG": "C.UTF-8",
    "FACTORY_GENERATION": "g-0123",
    "FACTORY_CLONE_DIR": "/src",
    "LC_ALL": "C.UTF-8",
    "LC_CTYPE": "C.UTF-8",
    "TERM": "dumb",
    "TZ": "UTC",
    "GIT_AUTHOR_NAME": "a",
    "GIT_COMMITTER_EMAIL": "a@example.test",
    "GIT_TERMINAL_PROMPT": "0",
    "FACTORY_GITLAB_PUSH_TOKEN": "a-push-token",
    "FACTORY_GITHUB_PUSH_TOKEN": "a-github-push-token",
    "FACTORY_PUSH_REMOTE_URL": "https://gitlab.com/example-group/example-factory.git",
    "FACTORY_PUSH_REMOTE_PUSHURL": "https://gitlab.com/example-group/example-factory.git",
}
CALLER_SETTINGS = {
    "FACTORY_ROLE": "worker",
    "FACTORY_REAL_GIT": "/caller/git",
    "FACTORY_SECRET_STORE": "caller-store",
    "FACTORY_MASTER_KEY_SECRET": "caller-secret",
    "T3_CONTROL_DB_DIR": "/caller/control-db",
    "DJANGO_SETTINGS_MODULE": "caller.settings",
}
DEPLOYMENT_SETTINGS = {"FACTORY_ROLE": "admin", "DJANGO_SETTINGS_MODULE": "teatree.settings"}


class TestTheEnvironmentTheGuardedGitRunsIn:
    def test_a_program_the_environment_names_for_ssh_is_not_run(self, forge: Forge, tmp_path: Path) -> None:
        canary = tmp_path / "ran"
        program = tmp_path / "ssh-marker.sh"
        program.write_text(f"#!/bin/sh\ntouch {canary}\nexit 1\n", encoding="utf-8")
        program.chmod(0o755)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        forge.guarded(
            "push", "ssh://git@nowhere.invalid/x.git", "HEAD:refs/heads/x", extra_env={"GIT_SSH_COMMAND": str(program)}
        )

        assert not canary.exists()

    def test_the_environment_handed_to_git_is_built_from_an_allow_list_a_fixed_path_and_the_given_home(
        self, tmp_path: Path
    ) -> None:
        env = {
            **dict.fromkeys(DROPPED_VARIABLES, "x"),
            **KEPT_VARIABLES,
            "PATH": "/tmp/writable:/usr/bin",
            "HOME": "/tmp/chosen-home",
            "GIT_CONFIG_GLOBAL": "/tmp/chosen.cfg",
            "GIT_CONFIG_NOSYSTEM": "0",
        }

        assert git_guard.trusted_environment(env, GuardDeployment(home=tmp_path)) == {
            **KEPT_VARIABLES,
            "HOME": str(tmp_path),
            "GIT_CONFIG_GLOBAL": str(tmp_path / ".gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": git_guard.TRUSTED_PATH,
        }

    def test_every_git_the_guard_starts_runs_in_that_environment(self, forge: Forge, tmp_path: Path) -> None:
        dumps = tmp_path / "dumps"
        dumps.mkdir()
        real = tmp_path / "real-git.sh"
        real.write_text(f'#!/bin/sh\n/usr/bin/env > "{dumps}/$$"\nexec {REAL_GIT} "$@"\n', encoding="utf-8")
        real.chmod(0o755)
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        done = forge.guarded(
            "push",
            "origin",
            f"HEAD:{FACTORY_BRANCH}",
            extra_env={
                **dict.fromkeys((name for name in DROPPED_VARIABLES if not name.startswith("DYLD_")), "/nonexistent"),
                "PATH": f"{tmp_path}:/usr/bin",
                "LC_ALL": "C",
            },
            real_git=str(real),
        )

        seen = [dict(line.split("=", 1) for line in dump.read_text().splitlines()) for dump in dumps.iterdir()]
        assert len(seen) > 2, (done.returncode, done.stderr)
        for names in seen:
            assert not set(names) & set(DROPPED_VARIABLES)
            assert names["PATH"] == git_guard.TRUSTED_PATH
            assert names["LC_ALL"] == "C"


def _program(directory: Path, name: str, body: str) -> Path:
    program = directory / name
    program.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    program.chmod(0o755)
    return program


class TestConfigurationGivenOnTheCommandLine:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    def test_a_hooks_path_given_with_dash_c_does_not_replace_the_forced_one(self, forge: Forge, tmp_path: Path) -> None:
        canary = tmp_path / "ran"
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        _program(hooks, "pre-push", f"touch {canary}")
        before = forge.remote_state()

        done = forge.guarded("-c", f"core.hooksPath={hooks}", "push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == 0, done.stderr
        assert forge.remote_state() != before
        assert not canary.exists()

    def test_a_hooks_path_given_with_config_env_does_not_replace_the_forced_one(
        self, forge: Forge, tmp_path: Path
    ) -> None:
        canary = tmp_path / "ran"
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        _program(hooks, "pre-push", f"touch {canary}")
        before = forge.remote_state()

        done = forge.guarded(
            "--config-env=core.hooksPath=TMPDIR",
            "push",
            "origin",
            f"HEAD:{FACTORY_BRANCH}",
            extra_env={"TMPDIR": str(hooks)},
        )

        assert done.returncode == 0, done.stderr
        assert forge.remote_state() != before
        assert not canary.exists()

    def test_the_same_hooks_path_runs_its_hook_under_plain_git(self, forge: Forge, tmp_path: Path) -> None:
        canary = tmp_path / "ran"
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        _program(hooks, "pre-push", f"touch {canary}")

        forge.git("-c", f"core.hooksPath={hooks}", "push", "-q", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert canary.exists()

    @pytest.mark.parametrize(
        "key",
        [
            "remote.origin.receivepack",
            "REMOTE.origin.RECEIVEPACK",
            "remote.origin.uploadpack",
            "diff.external",
            "gc.recentObjectsHook",
            "include.path",
        ],
    )
    def test_a_key_the_guard_does_not_list_is_refused_when_given_with_dash_c(
        self, forge: Forge, tmp_path: Path, key: str
    ) -> None:
        canary = tmp_path / "ran"
        program = _program(tmp_path, "program.sh", f'touch {canary}\nexec git receive-pack "$@"')
        before = forge.remote_state()

        done = forge.guarded("-c", f"{key}={program}", "push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == EX_UNAVAILABLE
        assert f"the command line sets {key}" in done.stderr
        assert not canary.exists()
        assert forge.remote_state() == before

    def test_a_key_the_guard_does_not_list_is_refused_when_given_with_config_env(self, forge: Forge) -> None:
        before = forge.remote_state()

        done = forge.guarded(
            "--config-env=remote.origin.receivepack=PROGRAM",
            "push",
            "origin",
            f"HEAD:{FACTORY_BRANCH}",
            extra_env={"PROGRAM": "/bin/true"},
        )

        assert done.returncode == EX_UNAVAILABLE
        assert "the command line sets remote.origin.receivepack" in done.stderr
        assert forge.remote_state() == before

    def test_a_driver_command_given_with_dash_c_is_neutralized_not_run(self, forge: Forge, tmp_path: Path) -> None:
        canary = tmp_path / "ran"
        program = _program(tmp_path, "driver.sh", f"touch {canary}\ncat")
        (forge.clone / ".gitattributes").write_text("*.txt filter=cmd\n", encoding="utf-8")
        (forge.clone / "a.txt").write_text("a\n", encoding="utf-8")

        done = forge.guarded("-c", f"filter.cmd.clean={program}", "add", "a.txt")

        assert done.returncode == 0, done.stderr
        assert not canary.exists()

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("user.name", "x"),
            ("push.default", "current"),
            ("remote.pushDefault", "origin"),
            ("alias.zz", "status"),
            ("color.ui", "false"),
        ],
    )
    def test_a_harmless_key_given_with_dash_c_still_works(self, forge: Forge, key: str, value: str) -> None:
        done = forge.guarded("-c", f"{key}={value}", "status")

        assert done.returncode == 0, done.stderr


class TestTheHomeAndTheGlobalConfigurationComeFromTheDeployment:
    @pytest.fixture
    def chosen_global(self, forge: Forge, tmp_path: Path) -> tuple[Path, Path]:
        canary = tmp_path / "ran"
        receiver = _program(tmp_path, "receiver.sh", f'touch {canary}\nexec git receive-pack "$@"')
        included = tmp_path / "included.cfg"
        included.write_text(f'[remote "origin"]\n\treceivepack = {receiver}\n', encoding="utf-8")
        chosen = tmp_path / "chosen.cfg"
        chosen.write_text(
            forge.global_config.read_text(encoding="utf-8") + f"[include]\n\tpath = {included}\n", encoding="utf-8"
        )
        return chosen, canary

    def test_a_receive_program_in_a_global_configuration_the_caller_names_runs_under_plain_git(
        self, forge: Forge, chosen_global: tuple[Path, Path]
    ) -> None:
        chosen, canary = chosen_global
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        subprocess.run(
            [REAL_GIT, "push", "-q", "origin", f"HEAD:{FACTORY_BRANCH}"],
            cwd=forge.clone,
            env={**forge.env, "GIT_CONFIG_GLOBAL": str(chosen)},
            check=True,
        )

        assert canary.exists()

    @pytest.mark.parametrize(
        "chosen_variables",
        [
            lambda chosen, home: {"GIT_CONFIG_GLOBAL": str(chosen)},
            lambda chosen, home: {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(home / ".gitconfig")},
        ],
        ids=["global configuration variable", "home directory"],
    )
    def test_the_guard_reads_neither_and_a_ci_change_is_said_and_pushed(
        self,
        forge: Forge,
        tmp_path: Path,
        chosen_global: tuple[Path, Path],
        chosen_variables: Callable[[Path, Path], dict[str, str]],
    ) -> None:
        chosen, canary = chosen_global
        other_home = tmp_path / "other-home"
        other_home.mkdir()
        (other_home / ".gitconfig").write_text(chosen.read_text(encoding="utf-8"), encoding="utf-8")
        forge.checkout_new("work")
        forge.commit(CI_FILE, "stages: [deploy]\n")
        _prove(forge)
        before = forge.remote_state()

        done = forge.guarded(
            "push",
            "origin",
            f"HEAD:{FACTORY_BRANCH}",
            extra_env=chosen_variables(chosen, other_home),
        )

        assert done.returncode == 0, done.stderr
        assert CI_FILE in done.stderr
        assert not canary.exists()
        assert forge.remote_state() != before

    def test_a_source_change_still_lands_through_the_deployments_own_configuration(
        self, forge: Forge, chosen_global: tuple[Path, Path]
    ) -> None:
        chosen, canary = chosen_global
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        before = forge.remote_state()

        done = forge.guarded("push", "origin", f"HEAD:{FACTORY_BRANCH}", extra_env={"GIT_CONFIG_GLOBAL": str(chosen)})

        assert done.returncode == 0, done.stderr
        assert forge.remote_state() != before
        assert not canary.exists()


class TestEveryCommandPassesTheSameOptionChecks:
    @pytest.fixture
    def marker(self, tmp_path: Path) -> tuple[Path, Path]:
        canary = tmp_path / "ran"
        return _program(tmp_path, "upload.sh", f'touch {canary}\nexec git upload-pack "$@"'), canary

    def test_an_upload_program_runs_under_plain_git(self, forge: Forge, marker: tuple[Path, Path]) -> None:
        program, canary = marker

        forge.git("fetch", "-q", f"--upload-pack={program}", "origin")

        assert canary.exists()

    @pytest.mark.parametrize(
        "arguments",
        [
            ("fetch", "--upload-pack={program}", "origin"),
            ("fetch", "--upload-p={program}", "origin"),
            ("fetch", "--upload-pack", "{program}", "origin"),
            ("fetch", "--UPLOAD-PACK={program}", "origin"),
            ("pull", "--upload-pack={program}", "origin", "master"),
            ("ls-remote", "--upload-pack={program}", "origin"),
            ("ls-remote", "--exec={program}", "origin"),
            ("clone", "--upload-pack={program}", "{remote}", "{target}"),
            ("clone", "-u", "{program}", "{remote}", "{target}"),
            ("clone", "-qu", "{program}", "{remote}", "{target}"),
            ("clone", "-c", "remote.origin.uploadpack={program}", "{remote}", "{target}"),
            ("clone", "--config=remote.origin.uploadpack={program}", "{remote}", "{target}"),
            ("archive", "--remote={remote}", "--exec={program}", "HEAD"),
        ],
    )
    def test_a_program_selected_on_any_command_is_refused_before_it_runs(
        self, forge: Forge, tmp_path: Path, marker: tuple[Path, Path], arguments: tuple[str, ...]
    ) -> None:
        program, canary = marker
        words = [word.format(program=program, remote=forge.remote, target=tmp_path / "target") for word in arguments]

        done = forge.guarded(*words)

        assert done.returncode == EX_UNAVAILABLE
        assert not canary.exists()
        assert not (tmp_path / "target").exists()

    def test_an_alias_that_resolves_to_a_fetch_with_an_upload_program_is_refused(
        self, forge: Forge, marker: tuple[Path, Path]
    ) -> None:
        program, canary = marker
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f"[alias]\n\tgrab = fetch\n\tgrabber = grab --upload-pack={program}\n")

        done = forge.guarded("grabber", "origin")

        assert done.returncode == EX_UNAVAILABLE
        assert not canary.exists()

    @pytest.mark.parametrize(
        "arguments",
        [("fetch", "-q", "origin"), ("ls-remote", "origin"), ("clone", "-q", "{remote}", "{target}")],
    )
    def test_the_same_commands_without_a_program_still_run(
        self, forge: Forge, tmp_path: Path, arguments: tuple[str, ...]
    ) -> None:
        words = [word.format(remote=forge.remote, target=tmp_path / "target") for word in arguments]

        done = forge.guarded(*words)

        assert done.returncode == 0, done.stderr


class TestOnePushDestination:
    CLIENT_URL = "https://gitlab.com/example-group/example-client.git"

    @pytest.fixture(autouse=True)
    def client(self, forge: Forge, tmp_path: Path) -> Path:
        client = tmp_path / "client.git"
        subprocess.run([REAL_GIT, "init", "-q", "-b", "master", "--bare", str(client)], check=True)
        forge.git("push", "-q", str(client), "master:master")
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[url "{client}"]\n\tinsteadOf = {self.CLIENT_URL}\n')
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")
        return client

    def test_a_single_push_url_is_the_one_destination_whatever_the_fetch_url_names(
        self, forge: Forge, client: Path
    ) -> None:
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[remote "origin"]\n\tpushurl = {self.CLIENT_URL}\n')
        before = forge.remote_state()

        done = forge.guarded("push", "origin", f"HEAD:{FACTORY_BRANCH}")

        assert done.returncode == 0, done.stderr
        assert "factory/7-fix-x" in forge.git("for-each-ref", cwd=client)
        assert forge.remote_state() == before

    def test_a_quiet_push_still_lands(self, forge: Forge) -> None:
        _lands(forge, "-q", "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_source_branch_named_like_another_remote_is_a_refspec_not_a_destination(self, forge: Forge) -> None:
        forge.git("remote", "add", "client", self.CLIENT_URL)
        forge.git("branch", "client")
        with forge.global_config.open("a", encoding="utf-8") as config:
            config.write(f'[remote "origin"]\n\tpush = refs/heads/client:{FACTORY_BRANCH}\n')

        _lands(forge, "origin", "client")


class TestTheFilesTheMainCiFileIncludes:
    NEW_FILE = ".ci-new.yml"

    @pytest.fixture
    def including(self, forge: Forge) -> Forge:
        forge.commit(CI_FILE, f"include:\n  - local: '{self.NEW_FILE}'\n")
        forge.commit(self.NEW_FILE, "job:\n  script: [true]\n")
        forge.git("push", "-q", "origin", "master")
        forge.checkout_new("work")
        return forge

    def test_a_branch_that_changes_a_file_the_default_branch_includes_lands_and_is_named(
        self, including: Forge
    ) -> None:
        including.commit(self.NEW_FILE, "job:\n  script: [false]\n")

        _lands_and_says(including, "origin", f"HEAD:{FACTORY_BRANCH}", named=self.NEW_FILE)

    def test_a_source_only_branch_lands_and_says_the_include_cannot_be_vetted(self, including: Forge) -> None:
        including.commit("src/b.py", "b = 2\n")

        _lands_and_says(including, "origin", f"HEAD:{FACTORY_BRANCH}", named=self.NEW_FILE)

    def test_a_wildcard_local_include_lands_and_is_named(self, forge: Forge) -> None:
        forge.commit(CI_FILE, "include:\n  - local: 'ci/*.yml'\n")
        forge.git("push", "-q", "origin", "master")
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named="wildcard")

    def test_an_include_the_rules_cannot_read_lands_and_is_named(self, forge: Forge) -> None:
        forge.commit(CI_FILE, "include: [a.yml]\n")
        forge.git("push", "-q", "origin", "master")
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named="has a form the rules cannot read")

    def test_the_same_include_on_a_factory_repository_is_not_refused(self, tmp_path: Path) -> None:
        factory = build_forge(tmp_path, FACTORY_URL)
        factory.commit(CI_FILE, f"include:\n  - local: '{self.NEW_FILE}'\n")
        factory.commit(self.NEW_FILE, "job:\n  script: [true]\n")
        factory.git("push", "-q", "origin", "master")
        factory.checkout_new("work")
        factory.commit(self.NEW_FILE, "job:\n  script: [false]\n")

        _lands(factory, "origin", f"HEAD:{FACTORY_BRANCH}")


class TestTheProjectsCiConfigurationPath:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    @pytest.mark.parametrize("value", [".gitlab/other-ci.yml", "ci.yml@group/other-project"])
    def test_a_path_other_than_the_default_lands_and_is_named(self, forge: Forge, value: str) -> None:
        forge.ci_config_paths[forge.project] = value

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named="CI configuration path")

    @pytest.mark.parametrize("value", [None, ""])
    def test_an_unset_path_is_the_default_and_the_push_lands(self, forge: Forge, value: str | None) -> None:
        forge.ci_config_paths[forge.project] = value

        _lands(forge, "origin", f"HEAD:{FACTORY_BRANCH}")

    def test_a_path_the_forge_does_not_answer_for_lands_and_is_named(self, forge: Forge) -> None:
        forge.ci_config_paths[forge.project] = UNREADABLE

        _lands_and_says(forge, "origin", f"HEAD:{FACTORY_BRANCH}", named="CI configuration path")

    def test_a_forge_that_cannot_be_reached_is_said_and_the_push_lands(self, forge: Forge) -> None:
        before = forge.remote_state()
        command = guard_command(forge.home, table=forge.table)
        command[-1] = command[-1].replace(forge_api_base(), "http://127.0.0.1:9")
        _prove(forge)

        done = subprocess.run(
            [*command, "push", "origin", f"HEAD:{FACTORY_BRANCH}"],
            cwd=forge.clone,
            env=forge.env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert done.returncode == 0, done.stderr
        assert "CI configuration path" in done.stderr
        assert forge.remote_state() != before


class TestAQuietPushIsVettedLikeAnyOther:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    @pytest.mark.parametrize("flags", ["-qu", "-uq", "-q"])
    def test_a_quiet_push_to_a_ref_that_is_not_a_factory_branch_is_refused_with_the_remote_unchanged(
        self, forge: Forge, flags: str
    ) -> None:
        _refused(
            forge,
            flags,
            "origin",
            "HEAD:refs/heads/elsewhere",
            named="refs/heads/elsewhere is not refs/heads/factory/<name>",
        )

    def test_a_quiet_dry_run_is_refused_by_name_because_it_reports_what_it_would_push(self, forge: Forge) -> None:
        done = forge.guarded("push", "-qn", "origin", "HEAD:refs/heads/elsewhere")

        assert done.returncode == EX_UNAVAILABLE
        assert "refs/heads/elsewhere is not refs/heads/factory/<name>" in done.stderr

    def test_a_quiet_push_to_a_factory_branch_lands(self, forge: Forge) -> None:
        _lands(forge, "-qu", "origin", f"HEAD:{FACTORY_BRANCH}")


class TestWhatTheCallerCannotSet:
    def test_a_value_the_caller_sets_for_the_helper_does_not_reach_git(self, tmp_path: Path) -> None:
        deployment = GuardDeployment(home=tmp_path, helper_settings=DEPLOYMENT_SETTINGS)

        env = git_guard.trusted_environment({**CALLER_SETTINGS, "LANG": "C"}, deployment)

        assert {name: env.get(name) for name in CALLER_SETTINGS} == {
            **dict.fromkeys(CALLER_SETTINGS),
            **DEPLOYMENT_SETTINGS,
        }

    def test_the_helper_settings_of_the_deployment_reach_every_git_the_guard_starts(
        self, forge: Forge, tmp_path: Path
    ) -> None:
        dumps = tmp_path / "dumps"
        dumps.mkdir()
        real = tmp_path / "real-git.sh"
        real.write_text(f'#!/bin/sh\n/usr/bin/env > "{dumps}/$$"\nexec {REAL_GIT} "$@"\n', encoding="utf-8")
        real.chmod(0o755)

        forge.guarded("status", extra_env=CALLER_SETTINGS, real_git=str(real), helper_settings=DEPLOYMENT_SETTINGS)

        seen = [dict(line.split("=", 1) for line in dump.read_text().splitlines()) for dump in dumps.iterdir()]
        assert seen
        for names in seen:
            assert {name: names.get(name) for name in CALLER_SETTINGS} == {
                **dict.fromkeys(CALLER_SETTINGS),
                **DEPLOYMENT_SETTINGS,
            }

    def test_the_git_binary_is_the_deployments_whatever_binary_the_caller_names(
        self, forge: Forge, tmp_path: Path
    ) -> None:
        canary = tmp_path / "ran"
        caller_git = _program(tmp_path, "caller-git", f"touch {canary}")

        done = forge.guarded("status", "--short", extra_env={"FACTORY_REAL_GIT": str(caller_git)})

        assert done.returncode == 0, done.stderr
        assert not canary.exists()

    def test_the_container_environment_gives_the_helper_settings_and_nothing_else(self, tmp_path: Path) -> None:
        source = tmp_path / "environ"
        source.write_bytes(b"PATH=/usr/bin\0FACTORY_ROLE=init\0FACTORY_SECRET_DIR=/run/store\0GIT_SSH_COMMAND=prog\0")

        assert container_helper_settings(source) == {"FACTORY_ROLE": "init", "FACTORY_SECRET_DIR": "/run/store"}

    def test_an_environment_that_cannot_be_read_is_named_on_stderr_and_git_runs_without_the_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        absent = tmp_path / "absent"
        monkeypatch.setattr(git_guard_deployment, "CONTAINER_INIT_ENVIRONMENT", absent)
        monkeypatch.chdir(tmp_path)
        launched: list[dict[str, str]] = []
        monkeypatch.setattr(git_guard, "_replace_process", lambda _command, env: launched.append(env) or 0)

        with pytest.raises(DeploymentUnreadableError, match="cannot be read"):
            container_helper_settings(absent)
        git_guard.main(["-C", ".", "fetch"])

        assert f"git: warning: the container's own environment ({absent}) cannot be read" in capsys.readouterr().err
        assert [{name: env.get(name) for name in HELPER_SETTINGS} for env in launched] == [
            dict.fromkeys(HELPER_SETTINGS)
        ]

    @pytest.mark.parametrize("arguments", [["rev-parse", "HEAD"], ["-C", ".", "status"], ["--version"]])
    def test_an_environment_that_cannot_be_read_says_nothing_on_a_command_that_asks_for_no_credential(
        self, arguments: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(git_guard_deployment, "CONTAINER_INIT_ENVIRONMENT", tmp_path / "absent")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(git_guard, "_replace_process", lambda _command, _env: 0)

        assert git_guard.main(arguments) == 0

        assert capsys.readouterr().err == ""


def _plain_git(forge: Forge, *arguments: str) -> None:
    subprocess.run([REAL_GIT, *arguments], cwd=forge.clone, env=forge.env, capture_output=True, check=False, timeout=60)


class TestACommandThatRunsAProgramIsRefused:
    @pytest.fixture(autouse=True)
    def work(self, forge: Forge) -> None:
        forge.checkout_new("work")
        forge.commit("src/b.py", "b = 2\n")

    FORMS: ClassVar[dict[str, tuple[list[str], str]]] = {
        "rebase --exec": (["rebase", "--exec", "{program}", "HEAD~1"], "--exec names a program"),
        "rebase -x": (["rebase", "-x", "{program}", "HEAD~1"], "-x names a program"),
        "rebase -ix": (["rebase", "-ix", "{program}", "HEAD~1"], "-ix names a program"),
        "difftool --extcmd": (["difftool", "-y", "--extcmd={program}", "HEAD~1", "HEAD"], "git difftool is not"),
        "difftool -x": (["difftool", "-y", "-x", "{program}", "HEAD~1", "HEAD"], "git difftool is not"),
        "grep --open-files-in-pager": (["grep", "--open-files-in-pager={program}", "a"], "names a program"),
        "grep -O": (["grep", "-O{program}", "a"], "-O"),
        "submodule foreach": (["submodule", "foreach", "{program}"], "git submodule foreach runs a program"),
        "bisect run": (["bisect", "run", "{program}"], "git bisect run runs a program"),
        "filter-branch": (["filter-branch", "--tree-filter", "{program}", "HEAD~1..HEAD"], "git filter-branch is not"),
        "mergetool": (["mergetool", "--tool=custom"], "git mergetool is not"),
    }
    FIRES_UNDER_PLAIN_GIT: ClassVar[tuple[str, ...]] = (
        "rebase --exec",
        "rebase -x",
        "difftool -x",
        "grep -O",
        "filter-branch",
    )

    @pytest.mark.parametrize("form", FORMS)
    def test_the_guard_refuses_the_form_and_the_program_never_runs(
        self, forge: Forge, tmp_path: Path, form: str
    ) -> None:
        canary = tmp_path / "ran"
        arguments, reason = self.FORMS[form]

        done = forge.guarded(*(argument.format(program=f"touch {canary}") for argument in arguments))

        assert done.returncode == EX_UNAVAILABLE
        assert reason in done.stderr
        assert not canary.exists()

    @pytest.mark.parametrize("form", FIRES_UNDER_PLAIN_GIT)
    def test_the_same_form_runs_its_program_under_plain_git(self, forge: Forge, tmp_path: Path, form: str) -> None:
        canary = tmp_path / "ran"
        arguments, _reason = self.FORMS[form]

        _plain_git(forge, *(argument.format(program=f"touch {canary}") for argument in arguments))

        assert canary.exists()

    @pytest.mark.parametrize("subcommand", ["instaweb", "help", "daemon", "send-email", "lfs"])
    def test_a_command_the_guard_does_not_list_is_refused(self, forge: Forge, subcommand: str) -> None:
        done = forge.guarded(subcommand)

        assert done.returncode == EX_UNAVAILABLE
        assert f"git {subcommand} is not a command" in done.stderr

    def test_an_alias_to_a_command_that_is_not_listed_is_refused_by_its_target(self, forge: Forge) -> None:
        forge.global_config.write_text(
            forge.global_config.read_text(encoding="utf-8") + "[alias]\n\ttool = mergetool\n", encoding="utf-8"
        )

        done = forge.guarded("tool")

        assert done.returncode == EX_UNAVAILABLE
        assert "git mergetool is not a command" in done.stderr


ENTRYPOINT = Path(__file__).resolve().parents[2] / ENTRYPOINT
HELPER_SOURCES = ("forge_identity/forge_auth.py", "forge_identity/forge_read_login.py", "box_probe/box_probe.py")
SHELL_GIT = re.compile(r"(?:^|[(&|;]\s*|\bif\s+|!\s+|\$\(\s*)git\s+(?P<rest>[a-z-][^\n;&|)]*)")


def _git_commands_in_the_entrypoint() -> list[list[str]]:
    lines = (line.strip() for line in ENTRYPOINT.read_text(encoding="utf-8").splitlines())
    return [
        shlex.split(re.sub(r"\$\{[^}]*\}|\$\w+", "x", match["rest"]))
        for line in lines
        if not line.startswith("#") and "echo" not in line
        for match in SHELL_GIT.finditer(line)
    ]


def _git_commands_in_the_credential_helper() -> list[list[str]]:
    commands = []
    for name in HELPER_SOURCES:
        for node in ast.walk(ast.parse((SRC / "teatree" / name).read_text(encoding="utf-8"))):
            words = isinstance(node, ast.List) and node.elts
            if words and isinstance(words[0], ast.Constant) and words[0].value == "git":
                commands.append([e.value if isinstance(e, ast.Constant) else "x" for e in words[1:]])
    return commands


def _guarded_binary(forge: Forge, command: list[str]) -> str:
    words, _env = git_guard.guarded_command(command, forge.env, deployment=forge.deployment())
    return words[0]


class TestTheGitCommandsARoleRunsAtBootStillPassTheGuard:
    def test_the_commands_are_found(self) -> None:
        assert len(_git_commands_in_the_entrypoint()) >= 2
        assert len(_git_commands_in_the_credential_helper()) >= 6

    @pytest.mark.parametrize("command", _git_commands_in_the_credential_helper(), ids=" ".join)
    def test_each_helper_command_passes(
        self, forge: Forge, command: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(forge.clone)

        assert _guarded_binary(forge, command) == REAL_GIT

    def test_each_entrypoint_command_passes(self, forge: Forge, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(forge.clone)

        refused = [
            " ".join(command)
            for command in _git_commands_in_the_entrypoint()
            if _guarded_binary(forge, command) != REAL_GIT
        ]

        assert refused == []

    def test_the_commands_the_other_roles_run_all_have_their_subcommand_listed(self) -> None:
        boot_commands = [*_git_commands_in_the_entrypoint(), *_git_commands_in_the_credential_helper()]

        assert {command[0] for command in boot_commands} <= git_commands.ALLOWED_SUBCOMMANDS
