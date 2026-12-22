"""Salvage primitive — capture-then-delete ordering against real git.

The load-bearing invariant: the source item is deleted ONLY after the forge
confirms the PR landed. A failed push / open / verify, or a credential in the content,
leaves the source intact — salvage never destroys the only copy on its own
failure.
"""

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import django.test
import pytest

from teatree.core.backend_protocols import PrOpenState, PullRequestSpec
from teatree.core.cleanup.cleanup_salvage import (
    SalvageHooks,
    SalvageRequest,
    SalvageResult,
    default_salvage_hooks,
    salvage_item,
)
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.management.commands._workspace.salvage import open_salvage_mr
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.utils.default_tip import RemoteTip
from teatree.utils.git_forge import ForgeGit
from tests._declared_repos import declaring, entry
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git


def _repo_with_feature(tmp: Path, *, body: str = "feature work\n", subject: str = "feat: ship") -> Path:
    remote = tmp / "remote.git"
    subprocess.run(
        [_GIT, "init", "-q", "--bare", "-b", "main", str(remote)], check=True, capture_output=True, env=_clean_env()
    )
    work = tmp / "work"
    work.mkdir()
    _run_git("init", "-q", "-b", "main", cwd=work)
    _run_git("config", "user.email", "t@t", cwd=work)
    _run_git("config", "user.name", "t", cwd=work)
    _run_git("remote", "add", "origin", str(remote), cwd=work)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    _run_git("commit", "-q", "-m", "initial", cwd=work)
    _run_git("push", "-q", "origin", "main", cwd=work)
    _run_git("fetch", "-q", "origin", cwd=work)
    _run_git("checkout", "-q", "-b", "feature", "main", cwd=work)
    (work / "f.txt").write_text(body, encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    _run_git("commit", "-q", "-m", subject, cwd=work)
    _run_git("checkout", "-q", "main", cwd=work)
    return work


class _Recorder:
    """Records the order of side-effecting hook calls so capture-vs-delete order is asserted."""

    def __init__(self, *, push_ok: bool = True, pr_url: str = "https://x/pr/1", verified: bool = True) -> None:
        self.push_ok = push_ok
        self.pr_url = pr_url
        self.verified = verified
        self.calls: list[str] = []

    def hooks(self) -> SalvageHooks:
        def push(_repo: str, _branch: str) -> bool:
            self.calls.append("push")
            return self.push_ok

        def open_pr(_repo: str, _branch: str, _target: str) -> str:
            self.calls.append("open_pr")
            return self.pr_url

        def verify(_repo: str, _branch: str) -> bool:
            self.calls.append("verify")
            return self.verified

        def delete() -> list[str]:
            self.calls.append("delete")
            return []

        return SalvageHooks(push=push, open_pr=open_pr, verify_landed=verify, delete_source=delete)


def test_captures_then_deletes_when_pr_verified(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path)
    rec = _Recorder(verified=True)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature"),
        rec.hooks(),
    )

    assert result.salvaged is True
    assert result.deleted is True
    assert rec.calls == ["push", "open_pr", "verify", "delete"], "delete must come LAST, after verify"
    branches = subprocess.run(
        [_GIT, "-C", str(work), "branch", "--format=%(refname:short)"],
        check=True,
        capture_output=True,
        text=True,
        env=_clean_env(),
    ).stdout
    assert "salvage/feature" in branches.split()


def test_does_not_delete_when_verification_fails(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path)
    rec = _Recorder(verified=False)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature"),
        rec.hooks(),
    )

    assert result.salvaged is True
    assert result.deleted is False, "an unverified landing must NOT delete the source"
    assert "delete" not in rec.calls


def test_does_not_delete_when_push_fails(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path)
    rec = _Recorder(push_ok=False)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature"),
        rec.hooks(),
    )

    assert result.salvaged is False
    assert result.deleted is False
    assert rec.calls == ["push"], "a failed push must short-circuit before open_pr/verify/delete"


def test_refuses_when_a_credential_is_present(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path, body="token = " + "glpat-" + "A" * 20 + "\n", subject="chore: add config")
    rec = _Recorder()

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature"),
        rec.hooks(),
    )

    assert result.salvaged is False
    assert result.deleted is False
    assert rec.calls == [], "the credential refusal must happen before any push/PR/delete"
    assert any("credential" in e for e in result.errors)


def test_words_about_a_secret_do_not_refuse(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path, body="password rotation notes\n", subject="docs: the secret rotation")
    rec = _Recorder(verified=True)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature"),
        rec.hooks(),
    )

    assert result.salvaged is True, result.errors
    assert rec.calls == ["push", "open_pr", "verify", "delete"]


def test_refuses_when_source_content_is_unreadable(tmp_path: Path) -> None:
    # #F4.6 leak: an UNREADABLE source (the ref does not resolve, so the strict
    # content probe raises) must REFUSE — the old lenient probe degraded to
    # ``["", ""]`` which the scanner read as "clean" and pushed the branch to a
    # public PR completely unscanned. No push/PR/delete may happen.
    work = _repo_with_feature(tmp_path)
    rec = _Recorder(verified=True)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="no-such-ref", salvage_branch="salvage/x"),
        rec.hooks(),
    )

    assert result.salvaged is False
    assert result.deleted is False
    assert rec.calls == [], "an unscannable source must refuse before any push/PR/delete"
    assert any("could not read the source content" in e for e in result.errors)


def test_refuses_when_there_is_no_unique_content_to_scan(tmp_path: Path) -> None:
    # A source ref with NO unique content vs target yields an empty scan corpus
    # ("unknown"). Refuse rather than push an unscanned (albeit empty) branch —
    # the final safety gate fails CLOSED on an inconclusive scan (#F4.6).
    work = _repo_with_feature(tmp_path)
    rec = _Recorder(verified=True)

    result = salvage_item(
        SalvageRequest(repo=str(work), source_ref="main", salvage_branch="salvage/main", target="origin/main"),
        rec.hooks(),
    )

    assert result.salvaged is False
    assert result.deleted is False
    assert rec.calls == []
    assert any("could not read the source content" in e for e in result.errors)


def test_default_push_hook_supplies_the_forge_credential(tmp_path: Path, db: None) -> None:
    """Salvage deletes the source once the branch lands, so its push must carry the credential.

    The owner-routed DB token must reach git under the explicit ``GITLAB_TOKEN`` key.
    """
    work = _repo_with_feature(tmp_path)
    gitlab_url = "https://gitlab.com/acme/repo.git"
    _run_git("remote", "set-url", "origin", gitlab_url, cwd=work)
    to_local_remote = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{tmp_path / 'remote.git'}.insteadOf",
        "GIT_CONFIG_VALUE_0": gitlab_url,
    }
    push_envs: list[dict[str, str]] = []
    real_popen = subprocess.Popen

    def spy(cmd: list[str], *, env: dict[str, str] | None = None, **kwargs: Any) -> subprocess.Popen[str]:
        if "push" in cmd:
            push_envs.append(dict(env or {}))
        if ("push" in cmd or "ls-remote" in cmd) and "--get-url" not in cmd:
            env = {**(env or {}), **to_local_remote}
        return real_popen(cmd, env=env, **kwargs)

    hooks = default_salvage_hooks(source_branch="feature", delete=lambda: True, open_pr=lambda *_: "")
    with (
        declaring([entry("repo", "acme/repo")]),
        patch(
            "teatree.core.forge_push.resolve_repo_token",
            return_value=ForgeTokenResolution("gitlab_token", "test", ForgeTokenState.TOKEN, token="routed-token"),
        ),
        patch("teatree.utils.run.subprocess.Popen", side_effect=spy),
        patch("teatree.core.push.new_commit_gate.remote_holdings", return_value=RemoteHoldings((), listed=True)),
        # the invented forge is reached through a rewrite of the transfers alone, which the listing's own check refuses
        patch.object(ForgeGit, "listing_refusal", return_value=""),
    ):
        assert hooks.push(str(work), "feature") is True

    assert push_envs, "the salvage hook never ran a git push"
    assert all(env.get("GITLAB_TOKEN") == "routed-token" for env in push_envs)


_MR_URL = "https://gitlab.com/acme/repo/-/merge_requests/7"
_HOST_SEAM = "teatree.core.management.commands._workspace.salvage.code_host_for_repo_from_overlay"
_PROBE_SEAM = "teatree.core.cleanup.cleanup_salvage.probe_open_pr"


class _FakeCodeHost:
    def __init__(self) -> None:
        self.specs: list[PullRequestSpec] = []

    def create_pr(self, spec: PullRequestSpec) -> dict[str, object]:
        self.specs.append(spec)
        return {"web_url": _MR_URL}

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN


class _SourceDeletion:
    def __init__(self) -> None:
        self.runs = 0

    def __call__(self) -> list[str]:
        self.runs += 1
        return []


def _salvage_with_the_default_mr_hooks(work: Path, deletion: _SourceDeletion) -> SalvageResult:
    main = subprocess.run([_GIT, "-C", str(work), "rev-parse", "main"], check=True, capture_output=True, text=True)
    _run_git("remote", "set-url", "origin", "https://gitlab.com/acme/repo.git", cwd=work)
    hooks = replace(
        default_salvage_hooks(source_branch="feature", delete=deletion, open_pr=open_salvage_mr),
        push=lambda _repo, _branch: True,
    )
    request = SalvageRequest(repo=str(work), source_ref="feature", salvage_branch="salvage/feature")
    with patch.object(ForgeGit, "branch_tip", return_value=RemoteTip(main.stdout.strip(), held=True)):
        return salvage_item(request, hooks)


class TestTheDefaultHooksOpenTheMr(django.test.TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def test_the_default_hooks_open_the_gitlab_mr_from_the_whole_change_and_delete_once_it_is_confirmed(self) -> None:
        work = _repo_with_feature(self.tmp_path, subject="feat: ship\n\nwhy it ships")
        host = _FakeCodeHost()
        deletion = _SourceDeletion()

        with patch(_HOST_SEAM, return_value=host), patch(_PROBE_SEAM, return_value=PrProbe.found(_MR_URL)) as probe:
            result = _salvage_with_the_default_mr_hooks(work, deletion)

        assert (result.salvaged, result.deleted, result.pr_url) == (True, True, _MR_URL)
        [spec] = host.specs
        assert (spec.repo, spec.branch, spec.title, spec.target_branch) == (
            "acme/repo",
            "salvage/feature",
            "feat: ship",
            "main",
        )
        assert spec.description.startswith("feat: ship\n\n## What\nwhy it ships\n\n## Why\nNot judged")
        probe.assert_called_once_with(str(work), "salvage/feature")
        assert deletion.runs == 1

    def test_the_source_is_kept_while_the_forge_does_not_confirm_the_mr(self) -> None:
        for number, probe in enumerate((PrProbe.none(), PrProbe.unknown())):
            with self.subTest(probe=probe):
                root = self.tmp_path / str(number)
                root.mkdir()
                work = _repo_with_feature(root)
                deletion = _SourceDeletion()

                with patch(_HOST_SEAM, return_value=_FakeCodeHost()), patch(_PROBE_SEAM, return_value=probe):
                    result = _salvage_with_the_default_mr_hooks(work, deletion)

                assert (result.salvaged, result.deleted, result.pr_url) == (True, False, _MR_URL)
                assert deletion.runs == 0
                assert any("could not verify the PR landed" in error for error in result.errors)


def test_the_source_is_kept_when_no_code_host_can_open_the_mr(tmp_path: Path) -> None:
    work = _repo_with_feature(tmp_path)
    deletion = _SourceDeletion()

    with patch(_HOST_SEAM, return_value=None), patch(_PROBE_SEAM) as probe:
        result = _salvage_with_the_default_mr_hooks(work, deletion)

    assert (result.salvaged, result.deleted) == (False, False)
    assert deletion.runs == 0
    probe.assert_not_called()
    assert any("PR open failed" in error for error in result.errors)
