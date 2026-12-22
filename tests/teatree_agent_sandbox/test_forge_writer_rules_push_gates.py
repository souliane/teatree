"""`t3 push` is refused by name before the wrapper, whether or not the sandbox is demanded."""

from pathlib import Path

import pytest

from teatree.agent_sandbox import bot_forge_read
from teatree.agent_sandbox.push_gates import (
    PushGateRefusedError,
    ci_findings,
    refuse_ungated_push,
    sandbox_push_verdict,
)
from teatree.core.forge_push_refs import BranchRef
from teatree.seam_default import overlay_settings
from teatree.utils.git_forge import ForgeGit
from tests._forge_rules_git_kit import CI_FILE, FACTORY_URL, RULED_URL, UNREADABLE, Forge, build_forge, forge_api_base

FACTORY_BRANCH = "refs/heads/factory/7-fix-x"


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    built = build_forge(tmp_path)
    for name, value in built.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(overlay_settings, "GITLAB_URL", f"{forge_api_base()}/{built.table}/api/v4")
    monkeypatch.setattr(bot_forge_read, "factory_bot_token", lambda: "a-bot-token")
    built.checkout_new("work")
    return built


def _verdict(forge: Forge, branch: str = f"HEAD:{FACTORY_BRANCH}"):
    return sandbox_push_verdict(
        forge=ForgeGit(str(forge.clone), "origin"), branch=BranchRef.resolve(repo=str(forge.clone), branch=branch)
    )


def _findings(forge: Forge):
    return ci_findings(str(forge.clone), remote="origin", local_sha=forge.git("rev-parse", "HEAD"))


class TestTheVerdictWithTheSandboxNotDemanded:
    def test_a_source_only_range_to_a_factory_branch_has_no_verdict(self, forge: Forge) -> None:
        forge.commit("src/b.py", "b = 2\n")

        assert _verdict(forge) is None

    def test_a_commit_that_changes_the_pipeline_file_is_not_refused_and_is_named_as_a_finding(
        self, forge: Forge
    ) -> None:
        forge.commit(CI_FILE, "stages: [deploy]\n")

        assert _verdict(forge) is None
        assert _findings(forge).changed == (CI_FILE,)

    def test_a_replace_ref_does_not_change_what_the_range_is_read_as(self, forge: Forge) -> None:
        changed = forge.commit(CI_FILE, "stages: [deploy]\n")
        unchanged = forge.git("commit-tree", "HEAD~1^{tree}", "-p", "HEAD~1", "-m", "same tree as the parent")
        forge.git("replace", changed, unchanged)

        assert _verdict(forge) is None
        assert _findings(forge).changed == (CI_FILE,)

    def test_a_branch_that_is_not_under_factory_is_refused_by_name(self, forge: Forge) -> None:
        forge.commit("src/b.py", "b = 2\n")

        verdict = _verdict(forge, "HEAD:7-fix-x")

        assert verdict is not None
        assert "refs/heads/7-fix-x is not refs/heads/factory/<name>" in verdict.detail

    def test_unfinished_work_published_as_a_rescue_branch_has_no_verdict(self, forge: Forge) -> None:
        forge.commit("src/b.py", "b = 2\n")

        assert _verdict(forge, "HEAD:factory/rescue/7-fix-x") is None

    def test_the_same_pipeline_change_to_a_factory_repository_has_no_verdict(self, tmp_path: Path) -> None:
        factory = build_forge(tmp_path, FACTORY_URL)
        factory.checkout_new("work")
        factory.commit(CI_FILE, "stages: [deploy]\n")

        assert _verdict(factory, "HEAD:7-fix-x") is None


class TestTheEntryPointFastPushAndEvalHealCall:
    def test_it_raises_with_the_rule_that_refused(self, forge: Forge) -> None:
        sha = forge.commit("src/b.py", "b = 2\n")

        with pytest.raises(PushGateRefusedError, match="is not refs/heads/factory"):
            refuse_ungated_push(str(forge.clone), remote="origin", ref="refs/heads/7-fix-x", local_sha=sha)

    def test_it_returns_for_a_pipeline_change_which_is_a_finding_and_not_a_refusal(self, forge: Forge) -> None:
        sha = forge.commit(CI_FILE, "stages: [deploy]\n")

        assert refuse_ungated_push(str(forge.clone), remote="origin", ref=FACTORY_BRANCH, local_sha=sha) is None

    def test_it_returns_for_a_source_only_range(self, forge: Forge) -> None:
        sha = forge.commit("src/b.py", "b = 2\n")

        assert refuse_ungated_push(str(forge.clone), remote="origin", ref=FACTORY_BRANCH, local_sha=sha) is None


class TestTheProjectsCiConfigurationPathIsReadForTheWorkersPush:
    @pytest.mark.parametrize("value", [".gitlab/other-ci.yml", UNREADABLE])
    def test_a_path_other_than_the_default_or_one_the_forge_does_not_answer_for_is_a_finding_and_no_refusal(
        self, forge: Forge, value: str
    ) -> None:
        forge.ci_config_paths[forge.project] = value
        forge.commit("src/b.py", "b = 2\n")

        assert _verdict(forge) is None
        assert "CI configuration path" in _findings(forge).unverified

    @pytest.mark.parametrize("value", [None, ""])
    def test_an_unset_path_is_the_default_and_leaves_no_verdict(self, forge: Forge, value: str | None) -> None:
        forge.ci_config_paths[forge.project] = value
        forge.commit("src/b.py", "b = 2\n")

        assert _verdict(forge) is None

    def test_a_file_the_main_ci_file_includes_outside_the_protected_row_is_a_finding_and_no_refusal(
        self, forge: Forge
    ) -> None:
        forge.checkout_new("main-ci", "master")
        forge.commit(CI_FILE, "include:\n  - local: '.ci-new.yml'\n")
        forge.commit(".ci-new.yml", "job:\n  script: [true]\n")
        forge.git("push", "-q", "origin", "main-ci:master")
        forge.commit("src/b.py", "b = 2\n")

        assert _verdict(forge) is None
        assert ".ci-new.yml" in _findings(forge).unverified


def test_a_fetch_address_naming_another_repository_leaves_a_ci_change_unverified(forge: Forge) -> None:
    forge.commit(CI_FILE, "stages: [deploy]\n")
    other = forge.root / "other.git"
    forge.git("init", "-q", "--bare", "-b", "master", str(other))
    forge.git("push", "-q", str(other), "HEAD:refs/heads/master")
    forge.git("remote", "set-url", "origin", str(other))
    forge.git("remote", "set-url", "--push", "origin", RULED_URL)

    found = _findings(forge)

    assert found.changed == ()
    assert "cannot be read" in found.unverified
