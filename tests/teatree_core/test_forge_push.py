"""Integration tests for the ``t3 push`` seam.

Real git repos under ``tmp_path`` with a local bare ``origin``; the only faked
things are the environment (credential chain) and the overlay getter. Fixture
secrets are assembled at runtime so this file carries no literal token.
"""

import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from teatree.core import forge_push, forge_push_verdict
from teatree.core.forge_push import (
    PUSH_TIMEOUT_SECONDS,
    ObservedRemoteRef,
    PushOutcome,
    push_branch,
    resolve_forge_credential,
    scrub_token,
)
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import (
    PUSH_EXIT_CODES,
    CredentialSource,
    ForgeCredential,
    GitPushError,
    PushFailure,
    credential_failure_hint,
)
from teatree.core.push.remote_urls import remote_url_embeds_credential
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.utils import git_forge, git_run
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CompletedProcess, TimeoutExpired
from tests._declared_repos import declare, entry
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import stub_overlay
from tests._unreadable_file import skip_if_root

FAKE_TOKEN = "gh" + "p_" + "x" * 36
FAKE_GITLAB_TOKEN = "gl" + "pat-" + "x" * 20

_ABORT_EMITTER_LINES = (
    "worker 'gw0' crashed while running 'tests/test_x.py::test_y'",
    "replacing crashed worker gw0",
    "Cannot allocate memory",
    "OSError: [Errno 12] Cannot allocate memory",
    "E   OSError: [Errno 12] Cannot allocate memory",
    "bash: fork: Cannot allocate memory",
    ".git/hooks/pre-push: line 3: fork: Cannot allocate memory",
    "caused by: Cannot allocate memory (os error 12)",
    "cause: Cannot allocate memory (os error 12)",
    "error: cannot fork() for git-remote-https: Cannot allocate memory",
    "fatal: mmap failed: Cannot allocate memory",
    "MemoryError",
    "E   MemoryError",
)
_PYTEST_REPORT_SHAPES = (
    "FAILED {node}[{line}] - assert 1",
    "{node}[{line}] FAILED   [ 50%]",
    "[gw0] [ 50%] FAILED {node}[{line}]",
    "_____ {header}[{line}] _____",
)
_GIT_ABORTED_PUSH = "error: failed to push some refs to '../origin.git'"


def _install_pre_push_hook(clone: Path, body: str) -> Path:
    hook = clone / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{body}")
    hook.chmod(0o755)
    return hook


def _failing_gate_verdict(gate_output: str) -> PushFailure:
    return GitPushError(
        returncode=1,
        stderr=f"{gate_output}\n{_GIT_ABORTED_PUSH}",
        pre_push_hook=".git/hooks/pre-push",
        credential=ForgeCredential(token=FAKE_TOKEN, source=CredentialSource.OVERLAY_ROUTE),
    ).failure


@pytest.fixture
def clone_with_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working clone whose ``origin`` is a local bare repo (a real push target)."""
    declare(
        monkeypatch,
        [
            entry("lab", "acme/widget"),
            entry("hub", "acme/widget", forge="github"),
            entry("engine", "build-bot/engine"),
        ],
    )
    remote = make_git_repo(tmp_path / "origin.git", bare=True)
    clone = make_git_repo(tmp_path / "clone")
    run_git(clone, "remote", "add", "origin", str(remote))
    run_git(clone, "checkout", "-q", "-b", "feature")
    (clone / "file.txt").write_text("work\n")
    run_git(clone, "add", "file.txt")
    run_git(clone, "commit", "-q", "-m", "work")
    return clone


@pytest.fixture(autouse=True)
def _commit_identity_readable(db: None) -> None:
    """The ship step reads the factory's commit identity before every push and refuses one it cannot read."""


@pytest.fixture
def listed_remote() -> Iterator[MagicMock]:
    """The remote's heads, listed: a push to a remote that is not there never reaches the network for them."""
    with patch(
        "teatree.core.push.new_commit_gate.remote_holdings", return_value=RemoteHoldings((), listed=True)
    ) as listing:
        yield listing


class _SpyingRun:
    """Records every argv it is handed, then delegates to the real runner."""

    def __init__(self, inner: Callable[..., CompletedProcess[str]]) -> None:
        self._inner = inner
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        self.commands.append(list(cmd))
        return self._inner(cmd, **kwargs)


class _RecordingRun:
    """A push-runner stand-in that records each push and reports success; the read-back finds nothing landed."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.expected_codes: list[object] = []

    def __call__(
        self,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        expected_codes: object = (0,),
        **_: object,
    ) -> subprocess.CompletedProcess[str]:
        if "ls-remote" in cmd:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        self.commands.append(cmd)
        self.envs.append(dict(env or {}))
        self.expected_codes.append(expected_codes)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")


def _the_push_answers(answer: CompletedProcess[str]) -> Callable[..., CompletedProcess[str]]:
    """The push gets *answer*; every read of the remote runs for real."""
    real_run = git_forge.run_bounded_group

    def run(cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        return answer if "push" in cmd else real_run(cmd, **kwargs)

    return run


def _pushes_time_out(captured: dict[str, float | None] | None = None) -> Callable[..., CompletedProcess[str]]:
    """Every push hangs past its bound, recording the bound it was given; every read of the remote runs for real."""
    real_run = git_forge.run_bounded_group

    def run(cmd: list[str], *, timeout: float | None = None, **kwargs: Any) -> CompletedProcess[str]:
        if "push" not in cmd:
            return real_run(cmd, timeout=timeout, **kwargs)
        if captured is not None:
            captured.setdefault("timeout", timeout)
        raise TimeoutExpired(cmd, timeout)

    return run


def _unsent_push() -> Callable[..., CompletedProcess[str]]:
    """The push goes nowhere; what the remote holds is read from the remote itself."""
    pushes, real_run = _RecordingRun(), git_forge.run_bounded_group

    def run(cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        return real_run(cmd, **kwargs) if "ls-remote" in cmd else pushes(cmd, **kwargs)

    return run


def _strict_routes(**routes: ForgeTokenResolution) -> Callable[..., ForgeTokenResolution]:
    def resolve(repo: str, *, credential: str) -> ForgeTokenResolution:
        _ = repo
        assert credential in routes, f"push asked for {credential!r}; this remote routes only {sorted(routes)}"
        return routes[credential]

    return resolve


class TestResolveForgeCredential:
    def test_uses_the_owning_overlay_route_despite_hostile_ambient(self) -> None:
        routed = ForgeTokenResolution(
            "gitlab_token",
            "owner",
            ForgeTokenState.TOKEN,
            token=FAKE_GITLAB_TOKEN,
            pass_key="owner/gitlab",
        )
        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "hostile-gitlab"}, clear=False),
            patch("teatree.core.forge_push.resolve_repo_token", return_value=routed) as resolve,
        ):
            credential = resolve_forge_credential("/repo")

        resolve.assert_called_once_with("/repo", credential="gitlab_token")
        assert credential.token == FAKE_GITLAB_TOKEN
        assert credential.source is CredentialSource.OVERLAY_ROUTE
        assert "pass" not in credential.source.value
        assert credential.state is ForgeTokenState.TOKEN

    @pytest.mark.parametrize("state", [ForgeTokenState.UNSET, ForgeTokenState.UNREADABLE])
    def test_preserves_empty_route_state_and_refuses_ambient(self, state: ForgeTokenState) -> None:
        routed = ForgeTokenResolution("gitlab_token", "owner", state, detail=f"route is {state.value}")
        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": FAKE_GITLAB_TOKEN}, clear=False),
            patch("teatree.core.forge_push.resolve_repo_token", return_value=routed),
        ):
            credential = resolve_forge_credential("/repo")

        assert credential.token == ""
        assert credential.source is CredentialSource.OVERLAY_ROUTE
        assert credential.state is state


class TestRemoteUrlEmbedsCredential:
    def test_flags_a_token_in_the_userinfo(self) -> None:
        assert remote_url_embeds_credential(f"https://{FAKE_TOKEN}@github.com/acme/app.git")

    def test_flags_a_password_component(self) -> None:
        url = "https://user:hunter2@github.com/acme/app.git"  # privacy-scan:allow (fake test credential, not PII)
        assert remote_url_embeds_credential(url)

    def test_leaves_a_plain_https_remote_alone(self) -> None:
        assert not remote_url_embeds_credential("https://github.com/acme/app.git")

    def test_leaves_an_scp_style_ssh_remote_alone(self) -> None:
        assert not remote_url_embeds_credential("git@github.com:acme/app.git")

    def test_a_malformed_url_is_not_flagged_and_does_not_raise(self) -> None:
        url = "https://[oops@github.com/acme/app.git"  # privacy-scan:allow (malformed fixture URL, not PII)
        assert not remote_url_embeds_credential(url)


class TestCredentialFailureHint:
    def test_names_the_token_sources_when_none_resolved(self) -> None:
        credential = ForgeCredential(
            token="",
            source=CredentialSource.OVERLAY_ROUTE,
            state=ForgeTokenState.UNSET,
            detail="gitlab_token_pass_key is unset",
        )
        hint = credential_failure_hint("fatal: could not read Username for 'https://gitlab.com'", credential)
        assert "routed forge token" in hint
        assert "owning overlay" in hint

    def test_names_the_token_scope_when_a_token_was_supplied(self) -> None:
        credential = ForgeCredential(token=FAKE_GITLAB_TOKEN, source=CredentialSource.OVERLAY_ROUTE)
        hint = credential_failure_hint("fatal: Authentication failed for 'https://gitlab.com'", credential)
        assert "write access" in hint
        assert "gh " not in hint
        assert FAKE_GITLAB_TOKEN not in hint

    def test_is_silent_for_a_failure_that_is_not_about_credentials(self) -> None:
        credential = ForgeCredential(token=FAKE_GITLAB_TOKEN, source=CredentialSource.OVERLAY_ROUTE)
        assert credential_failure_hint("! [rejected] feature -> feature (non-fast-forward)", credential) == ""


class TestScrubToken:
    def test_replaces_every_occurrence(self) -> None:
        assert scrub_token(f"a {FAKE_TOKEN} b {FAKE_TOKEN}", FAKE_TOKEN) == "a <redacted> b <redacted>"

    def test_empty_token_is_a_no_op(self) -> None:
        assert scrub_token("nothing to hide", "") == "nothing to hide"


class TestPushBranch:
    def test_pushes_the_current_branch_and_verifies_by_re_read(self, clone_with_origin: Path) -> None:
        outcome = push_branch(repo=clone_with_origin)

        assert outcome.ok, outcome.detail
        assert outcome.branch == "feature"
        assert outcome.remote == "origin"
        local_sha = run_git(clone_with_origin, "rev-parse", "HEAD")
        assert outcome.pushed_sha == local_sha

    def test_is_idempotent(self, clone_with_origin: Path) -> None:
        assert push_branch(repo=clone_with_origin).ok
        second = push_branch(repo=clone_with_origin)
        assert second.ok, second.detail
        assert second.pushed_sha == run_git(clone_with_origin, "rev-parse", "HEAD")

    def test_refuses_a_remote_url_that_embeds_a_credential(self, clone_with_origin: Path) -> None:
        run_git(
            clone_with_origin,
            "remote",
            "set-url",
            "origin",
            f"https://{FAKE_TOKEN}@github.example.invalid/acme/app.git",
        )

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert "embeds a credential" in outcome.detail
        assert FAKE_TOKEN not in outcome.detail
        assert "t3 push" in outcome.detail

    def test_refuses_a_detached_head(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "checkout", "-q", "--detach", "HEAD")

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert "detached HEAD" in outcome.detail
        assert "--branch HEAD:<branch>" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")

    def test_refuses_an_unknown_remote_without_touching_the_known_one(self, clone_with_origin: Path) -> None:
        outcome = push_branch(repo=clone_with_origin, remote="upstream")

        assert not outcome.ok
        assert "upstream" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")

    def test_child_env_disables_the_interactive_credential_prompt(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            push_branch(repo=clone_with_origin)

        seen = recorder.envs[-1]
        assert seen["GIT_TERMINAL_PROMPT"] == "0"
        assert seen["GIT_ASKPASS"] == ""
        assert seen["GCM_INTERACTIVE"] == "never"

    def test_push_uses_the_group_bounded_runner_and_accepts_its_verdict(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            push_branch(repo=clone_with_origin)

        assert recorder.commands
        assert recorder.expected_codes == [None]

    def test_the_push_options_for_a_merge_request_refuse_a_local_destination(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()
        lane = SimpleNamespace(
            token=FAKE_TOKEN,
            detail="as the operator",
            env={},
            push_options=("merge_request.create",),
            push_only_hold=None,
            merge_from="",
        )
        overlay = stub_overlay(push_lane=lambda *_: lane)

        with (
            patch("teatree.core.overlay_loader.get_all_overlays", return_value={"example": overlay}),
            patch("teatree.utils.git_forge.run_bounded_group", recorder),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert "push option cannot be admitted" in outcome.detail
        assert not recorder.commands

    def test_a_landed_push_says_why_its_merge_request_only_it_opens_is_not_opened(
        self, clone_with_origin: Path
    ) -> None:
        held = "the merge request waits for an admin's approval of the CI definition change"
        lane = SimpleNamespace(
            token=FAKE_TOKEN, detail="as the operator", env={}, push_options=(), push_only_hold=held, merge_from=""
        )

        with patch(
            "teatree.core.overlay_loader.get_all_overlays",
            return_value={"example": stub_overlay(push_lane=lambda *_: lane)},
        ):
            outcome = push_branch(repo=clone_with_origin, ship_opens_pr=True)

        assert outcome.ok, outcome.detail
        assert outcome.push_only_hold == held

    @pytest.mark.parametrize(
        ("branch", "ship", "opens"), [("feature", True, "feature"), ("feature", False, ""), ("HEAD:feature", True, "")]
    )
    def test_the_lane_is_told_the_branch_only_on_the_push_that_opens_its_merge_request(
        self, clone_with_origin: Path, branch: str, ship: bool, opens: str
    ) -> None:
        asked: list[tuple[object, ...]] = []
        lane = SimpleNamespace(
            token=FAKE_TOKEN, detail="as the operator", env={}, push_options=(), push_only_hold=None, merge_from=""
        )
        overlay = stub_overlay(push_lane=lambda *args: asked.append(args) or lane)

        with (
            patch("teatree.core.overlay_loader.get_all_overlays", return_value={"example": overlay}),
            patch("teatree.utils.git_forge.run_bounded_group", _RecordingRun()),
        ):
            push_branch(repo=clone_with_origin, branch=branch, ship_opens_pr=ship)

        assert [args[3] for args in asked] == [opens]

    def test_passes_the_token_as_gitlab_token_env_never_on_argv(
        self, clone_with_origin: Path, listed_remote: MagicMock
    ) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.example.invalid/acme/widget.git")
        routed = ForgeTokenResolution(
            "gitlab_token", "owner", ForgeTokenState.TOKEN, token=FAKE_GITLAB_TOKEN, pass_key="owner/gitlab"
        )
        recorder = _RecordingRun()
        with (
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(gitlab_token=routed)),
            patch("teatree.utils.git_forge.run_bounded_group", recorder),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.credential_source is CredentialSource.OVERLAY_ROUTE
        assert FAKE_GITLAB_TOKEN not in outcome.detail
        assert all(FAKE_GITLAB_TOKEN not in part for part in recorder.commands[-1])
        assert recorder.envs[-1]["GITLAB_TOKEN"] == FAKE_GITLAB_TOKEN
        assert FAKE_GITLAB_TOKEN not in run_git(clone_with_origin, "config", "--get", "remote.origin.url")

    @pytest.mark.parametrize(
        "route",
        [
            ("https://gitlab.example.invalid/acme/widget.git", "gitlab_token", "GITLAB_TOKEN"),
            ("https://github.com/acme/widget.git", "github_token", "FACTORY_GITHUB_PUSH_TOKEN"),
        ],
    )
    def test_each_forge_s_routed_token_reaches_its_git_helper_variable_only(
        self, clone_with_origin: Path, listed_remote: MagicMock, monkeypatch: pytest.MonkeyPatch, route: tuple[str, ...]
    ) -> None:
        url, credential, variable = route
        for inherited in ("FACTORY_GITLAB_PUSH_TOKEN", "FACTORY_GITHUB_PUSH_TOKEN"):
            monkeypatch.setenv(inherited, "an-inherited-push-token")
        run_git(clone_with_origin, "remote", "set-url", "origin", url)
        routed = ForgeTokenResolution(credential, "owner", ForgeTokenState.TOKEN, token=FAKE_TOKEN, pass_key="o/t")
        recorder = _RecordingRun()
        with (
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(**{credential: routed})),
            patch("teatree.core.push.factory_commit_identity.remote_is_proven_private", return_value=True),
            patch("teatree.utils.git_forge.run_bounded_group", recorder),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert recorder.envs, outcome
        assert recorder.envs[-1][variable] == FAKE_TOKEN
        assert "an-inherited-push-token" not in recorder.envs[-1].values()
        assert all(FAKE_TOKEN not in part for part in recorder.commands[-1])

    def test_a_github_push_with_no_routed_token_is_refused_and_never_sent(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://github.com/acme/widget.git")
        unset = ForgeTokenResolution("github_token", "owner", ForgeTokenState.UNSET)
        with (
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(github_token=unset)),
            patch("teatree.utils.git_forge.run_bounded_group") as push,
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.CREDENTIAL
        assert "github_token_pass_key" in outcome.detail
        push.assert_not_called()

    def test_gitlab_push_sets_gitlab_token_env_not_gh_token(
        self, clone_with_origin: Path, listed_remote: MagicMock
    ) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.example.invalid/acme/widget.git")
        routed = ForgeTokenResolution(
            "gitlab_token", "owner", ForgeTokenState.TOKEN, token=FAKE_GITLAB_TOKEN, pass_key="owner/gitlab"
        )
        recorder = _RecordingRun()
        with (
            patch.dict(
                os.environ,
                {"GITLAB_TOKEN": "hostile-gitlab"},
                clear=True,
            ),
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(gitlab_token=routed)),
            patch("teatree.utils.git_forge.run_bounded_group", recorder),
        ):
            push_branch(repo=clone_with_origin)

        seen = recorder.envs[-1]
        assert seen["GITLAB_TOKEN"] == FAKE_GITLAB_TOKEN
        assert "GH_TOKEN" not in seen
        assert listed_remote.call_args.kwargs["env_override"]["GITLAB_TOKEN"] == FAKE_GITLAB_TOKEN

    @pytest.mark.parametrize("state", [ForgeTokenState.UNSET, ForgeTokenState.UNREADABLE])
    def test_gitlab_push_refuses_hostile_ambient_when_owner_route_is_empty(
        self, clone_with_origin: Path, state: ForgeTokenState
    ) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.com/acme/widget.git")
        routed = ForgeTokenResolution("gitlab_token", "owner", state, detail=f"owner route is {state.value}")
        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": FAKE_GITLAB_TOKEN}, clear=False),
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(gitlab_token=routed)),
            patch("teatree.utils.git_forge.run_bounded_group") as push,
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.CREDENTIAL
        assert state.value in outcome.detail
        assert "refusing ambient" in outcome.detail
        assert "gitlab_token_pass_key" in outcome.detail
        push.assert_not_called()

    def test_a_push_the_identity_ladder_refuses_names_the_ladder_s_own_reason(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.example.invalid/acme/widget.git")
        reason = "capability missing git_push on acme/widget: the branch is outside the push namespace"
        lane = SimpleNamespace(token="", detail=reason, env={}, push_options=(), push_only_hold=None, merge_from="")
        unset = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.UNSET, detail="owner route is unset")
        with (
            patch(
                "teatree.core.overlay_loader.get_all_overlays",
                return_value={"example": stub_overlay(push_lane=lambda *_: lane)},
            ),
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(gitlab_token=unset)),
            patch("teatree.utils.git_forge.run_bounded_group") as push,
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert (outcome.ok, outcome.failure) == (False, PushFailure.CREDENTIAL)
        assert reason in outcome.detail
        assert "pass_key" not in outcome.detail
        push.assert_not_called()

    @pytest.mark.parametrize(
        "url",
        [
            "git@gitlab.example.invalid:acme/widget.git",
            "ssh://git@gitlab.example.invalid/acme/widget.git",
            "http://gitlab.example.invalid/acme/widget.git",
        ],
    )
    def test_non_https_gitlab_push_is_not_routed_or_refused_for_a_missing_gitlab_token(
        self, clone_with_origin: Path, url: str, listed_remote: MagicMock
    ) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", url)
        unset = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.UNSET, detail="owner route is unset")
        recorder = _RecordingRun()
        with (
            patch("teatree.core.forge_push.resolve_repo_token", side_effect=_strict_routes(gitlab_token=unset)),
            patch("teatree.utils.git_forge.run_bounded_group", recorder),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is not PushFailure.CREDENTIAL
        assert recorder.commands

    @skip_if_root
    def test_a_prek_hook_it_cannot_repair_is_a_refusal_not_a_traceback(self, clone_with_origin: Path) -> None:
        hook = _install_pre_push_hook(
            clone_with_origin,
            '# File generated by prek: https://github.com/j178/prek\nPREK="/opt/elsewhere/prek"\nexec "$PREK" "$@"\n',
        )
        hook.chmod(0o555)

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.CONFIG
        assert str(hook) in outcome.detail

    def test_a_credential_refusal_leaves_the_shared_hooks_untouched(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.com/acme/widget.git")
        hook = _install_pre_push_hook(
            clone_with_origin,
            '# File generated by prek: https://github.com/j178/prek\nPREK="/opt/elsewhere/prek"\nexec "$PREK" "$@"\n',
        )
        before = hook.read_text(encoding="utf-8")
        unset = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.UNSET, detail="owner route is unset")

        with patch("teatree.core.forge_push.resolve_repo_token", return_value=unset):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.CREDENTIAL
        assert hook.read_text(encoding="utf-8") == before

    def test_never_silences_the_pre_push_hooks(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            push_branch(repo=clone_with_origin)

        pushed = recorder.commands[-1]
        assert "--no-verify" not in pushed
        assert "--force" not in pushed

    def test_force_with_lease_is_opt_in(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            push_branch(repo=clone_with_origin, force_with_lease=True)

        assert "--force-with-lease=refs/heads/feature:" in recorder.commands[-1]
        assert "--force" not in recorder.commands[-1]

    def test_a_failed_push_reports_the_git_error_and_is_not_ok(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", str(clone_with_origin / "missing.git"))

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.detail

    def test_a_credential_class_failure_carries_the_actionable_hint(self, clone_with_origin: Path) -> None:
        blocked = subprocess.CompletedProcess(
            args=["git", "push"],
            returncode=128,
            stdout="",
            stderr="fatal: could not read Username for 'https://gitlab.com': terminal prompts disabled",
        )
        with (
            patch(
                "teatree.core.forge_push.resolve_repo_token",
                return_value=ForgeTokenResolution(
                    "gitlab_token", "owner", ForgeTokenState.TOKEN, token=FAKE_GITLAB_TOKEN, pass_key="owner/gitlab"
                ),
            ),
            patch("teatree.utils.git_forge.run_bounded_group", side_effect=_the_push_answers(blocked)),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert "write access" in outcome.detail
        assert FAKE_GITLAB_TOKEN not in outcome.detail

    def test_timeout_is_bounded(self) -> None:
        assert pytest.approx(2700.0) == PUSH_TIMEOUT_SECONDS

    def test_a_push_that_timed_out_is_a_transport_refusal(self, clone_with_origin: Path) -> None:
        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=_pushes_time_out()):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT
        assert "timed out" in outcome.detail

    def test_a_timeout_after_the_remote_landed_is_reported_as_delivered(self, clone_with_origin: Path) -> None:
        def land_then_time_out(cmd: list[str], *, timeout: float, **kwargs: Any) -> CompletedProcess[str]:
            completed = subprocess.run(cmd, capture_output=True, text=True, check=False, env=kwargs.get("env"))
            assert completed.returncode == 0, completed.stderr
            if "push" not in cmd:
                return completed
            raise TimeoutExpired(cmd, timeout, output=completed.stdout, stderr=completed.stderr)

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=land_then_time_out):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.ok
        assert outcome.pushed_sha == run_git(clone_with_origin, "rev-parse", "HEAD")
        assert "deadline hit after landing" in outcome.detail


class TestPushTimeoutCoversTheHookChainNotJustTransport:
    """PUSH_TIMEOUT_SECONDS must bound hooks-plus-transport, and still be finite."""

    #: Longer than the OLD 300s bound, shorter than the current
    #: one — a hook chain that takes this long must still succeed under the fix.
    _SIMULATED_HOOK_PHASE_SECONDS = 400.0

    def test_a_hook_phase_past_the_old_bound_still_succeeds_under_the_current_one(
        self, clone_with_origin: Path
    ) -> None:
        """MUTATION: restore ``PUSH_TIMEOUT_SECONDS = 300.0`` → red."""
        real_run = git_forge.run_bounded_group  # captured BEFORE patching, so the fake can still delegate

        def clock_gated_run(cmd: list[str], *, timeout: float | None = None, **kwargs: Any) -> CompletedProcess[str]:
            """A fake clock: refuses the call if its budget is too small, else runs for real.

            No wall-clock sleep — the *requested timeout* stands in for "how long
            this push would need", so a too-small budget reproduces exactly what a
            real ``subprocess.run(timeout=...)`` would do without actually waiting.
            """
            if "push" in cmd and timeout is not None and timeout < self._SIMULATED_HOOK_PHASE_SECONDS:
                raise TimeoutExpired(cmd, timeout)
            return real_run(cmd, timeout=timeout, **kwargs)

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=clock_gated_run):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.ok, outcome.detail

    def test_a_genuine_transport_hang_is_still_bounded_not_infinite(self, clone_with_origin: Path) -> None:
        """MUTATION: pass ``timeout=None`` (drop the bound entirely) → red."""
        captured: dict[str, float | None] = {}

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=_pushes_time_out(captured)):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT
        # A real hang must still be caught by SOME finite bound — never `None` (an
        # unbounded wait) and never a value so large it is unbounded in practice.
        assert captured["timeout"] is not None
        assert 0 < captured["timeout"] < 4 * 3600


class TestPushOutcome:
    def test_is_json_serialisable_for_the_sub_agent_return_contract(self, clone_with_origin: Path) -> None:
        outcome = push_branch(repo=clone_with_origin)
        assert isinstance(outcome, PushOutcome)
        assert outcome.as_dict()["credential_source"] == outcome.credential_source.value


class TestTheRemoteSettlesWhetherThePushLanded:
    """An rc=0 ``git push`` is a claim; only a read of the remote settles it."""

    def test_a_push_that_exited_0_without_landing_is_not_reported_as_pushed(self, clone_with_origin: Path) -> None:
        with patch("teatree.utils.git_forge.run_bounded_group", _RecordingRun()):
            outcome = push_branch(repo=clone_with_origin)

        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")
        assert not outcome.ok
        assert outcome.failure is PushFailure.NOT_ON_REMOTE
        assert outcome.pushed_sha == ""
        assert "feature" in outcome.detail

    def test_a_remote_ref_left_behind_the_local_tip_is_not_reported_as_pushed(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "push", "-q", "--set-upstream", "origin", "feature")
        landed = run_git(clone_with_origin, "rev-parse", "HEAD")
        (clone_with_origin / "file.txt").write_text("more\n")
        run_git(clone_with_origin, "add", "file.txt")
        run_git(clone_with_origin, "commit", "-q", "-m", "more")

        with patch("teatree.utils.git_forge.run_bounded_group", _unsent_push()):
            outcome = push_branch(repo=clone_with_origin)

        assert landed != run_git(clone_with_origin, "rev-parse", "HEAD")
        assert not outcome.ok
        assert outcome.failure is PushFailure.REMOTE_SHA_MISMATCH
        assert landed in outcome.detail

    def test_a_remote_that_cannot_be_read_is_never_pushed_to(
        self, clone_with_origin: Path, listed_remote: MagicMock
    ) -> None:
        """An unreadable remote is an unknown, and an unknown is never a success: nothing is even sent."""
        run_git(clone_with_origin, "remote", "set-url", "origin", str(clone_with_origin / "gone.git"))
        pushes = _RecordingRun()
        real_run = git_forge.run_bounded_group

        def run(cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
            return real_run(cmd, **kwargs) if "ls-remote" in cmd else pushes(cmd, **kwargs)

        with patch("teatree.utils.git_forge.run_bounded_group", run):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT
        assert pushes.commands == []

    def test_a_verification_that_times_out_is_not_reported_as_pushed(self, clone_with_origin: Path) -> None:
        timed_out = TimeoutExpired("git", 1.0)

        pushed = _RecordingRun()

        def time_out_only_on_the_remote_read(cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
            if "ls-remote" in cmd and "--symref" not in cmd:
                raise timed_out
            return pushed(cmd, **kwargs)

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=time_out_only_on_the_remote_read):
            outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.UNVERIFIABLE

    def test_a_commit_landing_during_the_push_does_not_falsify_it(self, clone_with_origin: Path) -> None:
        """The tip is what was ASKED to be pushed, read before the attempt — not after."""

        def push_then_commit_locally(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            done = subprocess.run(cmd, capture_output=True, text=True, check=False, env=kwargs.get("env"))
            if "push" in cmd:
                (clone_with_origin / "later.txt").write_text("later\n")
                run_git(clone_with_origin, "add", "later.txt")
                run_git(clone_with_origin, "commit", "-q", "-m", "later")
            return done

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=push_then_commit_locally):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha != run_git(clone_with_origin, "rev-parse", "HEAD")

    def test_a_verified_push_carries_the_sha_observed_on_the_remote(self, clone_with_origin: Path) -> None:
        outcome = push_branch(repo=clone_with_origin)

        observed = run_git(clone_with_origin, "ls-remote", "origin", "refs/heads/feature").split()[0]
        assert outcome.ok, outcome.detail
        assert outcome.failure is PushFailure.NONE
        assert outcome.exit_code == 0
        assert outcome.pushed_sha == observed

    def test_a_stale_remote_tracking_ref_cannot_stand_in_for_the_remote(self, clone_with_origin: Path) -> None:
        """The local `origin/feature` is what this clone last heard, not what origin holds."""
        run_git(clone_with_origin, "push", "-q", "--set-upstream", "origin", "feature")
        run_git(clone_with_origin, "push", "-q", "--delete", "origin", "feature")

        with patch("teatree.utils.git_forge.run_bounded_group", _RecordingRun()):
            outcome = push_branch(repo=clone_with_origin)

        assert run_git(clone_with_origin, "rev-parse", "origin/feature", check=False)
        assert not outcome.ok
        assert outcome.failure is PushFailure.NOT_ON_REMOTE


class TestADefaultBranchIsNeverPushed:
    @pytest.mark.parametrize("force_with_lease", [False, True])
    def test_main_is_refused_and_nothing_is_sent(self, clone_with_origin: Path, force_with_lease: bool) -> None:
        run_git(clone_with_origin, "checkout", "-q", "main")

        outcome = push_branch(repo=clone_with_origin, branch="main", force_with_lease=force_with_lease)

        assert outcome.failure is PushFailure.CONFIG
        assert "'main' is a default branch" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")


class TestEveryCheckJudgesTheOneCommitThePushSends:
    def test_a_commit_landing_while_the_new_commits_are_checked_is_never_pushed(
        self, clone_with_origin: Path, listed_remote: MagicMock
    ) -> None:
        def committed_meanwhile(**_: object) -> str:
            run_git(clone_with_origin, "commit", "-q", "--allow-empty", "-m", "made while the commits were checked")
            return ""

        with patch("teatree.core.push.new_commit_gate.bot_push_error", side_effect=committed_meanwhile):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "moved since its commit was judged" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")


class TestAGateRefusalIsToldApartFromATransportFailure:
    """A refusing pre-push gate and a broken transport are different operator actions."""

    def test_a_gate_refusal_surfaces_the_gates_own_output_not_gits_outer_message(self, clone_with_origin: Path) -> None:
        _install_pre_push_hook(clone_with_origin, 'echo "push-gate: FULL sweep escalated, killed" >&2\nexit 1\n')

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_REFUSED
        assert "push-gate: FULL sweep escalated, killed" in outcome.detail
        assert "failed to push some refs" not in outcome.detail

    def test_a_gate_that_died_without_output_is_an_infrastructure_abort(self, clone_with_origin: Path) -> None:
        _install_pre_push_hook(clone_with_origin, "exit 137\n")

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_ABORTED
        assert "did not reach a verdict" in outcome.detail
        assert "infrastructure" in outcome.detail
        assert "not a finding against the branch" in outcome.detail
        assert "Nothing was verified and nothing was rejected" in outcome.detail

    def test_positive_oom_evidence_makes_a_finished_gate_failure_an_abort(self, clone_with_origin: Path) -> None:
        _install_pre_push_hook(clone_with_origin, 'echo "ordinary gate progress" >&2\nexit 1\n')

        with (
            patch.object(forge_push, "cgroup_v2_oom_kills", return_value=11),
            patch.object(forge_push_verdict, "cgroup_v2_oom_kills", return_value=12),
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_ABORTED
        assert "oom_kill delta: 1" in outcome.detail

    @pytest.mark.parametrize("marker", _ABORT_EMITTER_LINES)
    def test_gate_abort_markers_never_become_branch_refusals(self, clone_with_origin: Path, marker: str) -> None:
        _install_pre_push_hook(clone_with_origin, f'echo "{marker}" >&2\nexit 1\n')

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_ABORTED

    def test_a_refusal_merely_naming_an_abort_stays_a_refusal(self, clone_with_origin: Path) -> None:
        refusal = "FAILED tests/teatree_core/test_forge_push.py::test_gate_aborted_markers - assert 1 == 2"
        _install_pre_push_hook(clone_with_origin, f'echo "{refusal}" >&2\nexit 1\n')

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_REFUSED
        assert refusal in outcome.detail

    @pytest.mark.parametrize("line", _ABORT_EMITTER_LINES)
    @pytest.mark.parametrize("shape", _PYTEST_REPORT_SHAPES)
    def test_a_refusal_whose_test_id_embeds_an_abort_line_stays_a_refusal(
        self, request: pytest.FixtureRequest, shape: str, line: str
    ) -> None:
        abort_test = self.test_gate_abort_markers_never_become_branch_refusals.__name__
        node = "::".join([*request.node.nodeid.split("::")[:2], abort_test])
        report = shape.format(node=node, header=f"{type(self).__name__}.{abort_test}", line=line)

        assert _failing_gate_verdict(line) is PushFailure.GATE_ABORTED
        assert _failing_gate_verdict(report) is PushFailure.GATE_REFUSED

    @pytest.mark.parametrize(
        "quoted",
        [
            "# bash: fork: Cannot allocate memory",
            "- bash: fork: Cannot allocate memory",
            "tests/test_x.py:12: bash: fork: Cannot allocate memory",
            "error: secret 'bash: fork: Cannot allocate memory' in tests/test_x.py",
        ],
    )
    def test_a_gate_quoting_an_abort_line_stays_a_refusal(self, quoted: str) -> None:
        assert _failing_gate_verdict(quoted) is PushFailure.GATE_REFUSED

    def test_git_push_error_combines_stdout_and_stderr_before_classifying(self, clone_with_origin: Path) -> None:
        _install_pre_push_hook(clone_with_origin, "exit 0\n")
        killed = subprocess.CompletedProcess(
            args=["git", "push"],
            returncode=1,
            stdout="Cannot allocate memory\n",
            stderr="error: failed to push some refs to '../origin.git'\n",
        )

        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=_the_push_answers(killed)):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_ABORTED
        assert "Cannot allocate memory" in outcome.detail

    def test_a_non_fast_forward_is_not_blamed_on_the_gate(self, clone_with_origin: Path, tmp_path: Path) -> None:
        run_git(clone_with_origin, "push", "-q", "--set-upstream", "origin", "feature")
        other = make_git_repo(tmp_path / "other", initial_commit=False)
        run_git(other, "remote", "add", "origin", str(tmp_path / "origin.git"))
        run_git(other, "fetch", "-q", "origin")
        run_git(other, "checkout", "-q", "-B", "feature", "origin/feature")
        (other / "file.txt").write_text("theirs\n")
        run_git(other, "add", "file.txt")
        run_git(other, "commit", "-q", "-m", "theirs")
        run_git(other, "push", "-q", "origin", "feature")
        (clone_with_origin / "file.txt").write_text("mine\n")
        run_git(clone_with_origin, "add", "file.txt")
        run_git(clone_with_origin, "commit", "-q", "-m", "mine")
        _install_pre_push_hook(clone_with_origin, "exit 0\n")

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.NON_FAST_FORWARD
        assert "fetch" in outcome.detail

    def test_an_unreachable_remote_is_not_blamed_on_the_gate(
        self, clone_with_origin: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every teatree checkout has a pre-push hook, so absence of remote contact proves nothing."""
        _install_pre_push_hook(clone_with_origin, "exit 0\n")
        run_git(clone_with_origin, "remote", "set-url", "origin", "ssh://git@gitlab.example.invalid/acme/widget.git")

        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT

    def test_a_remote_side_rejection_is_not_blamed_on_the_gate(self, clone_with_origin: Path) -> None:
        declined = subprocess.CompletedProcess(
            args=["git", "push"],
            returncode=1,
            stdout="",
            stderr=(
                "To ../origin.git\n"
                " ! [remote rejected] feature -> feature (pre-receive hook declined)\n"
                "error: failed to push some refs to '../origin.git'\n"
            ),
        )
        _install_pre_push_hook(clone_with_origin, "exit 0\n")
        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=_the_push_answers(declined)):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.REMOTE_REJECTED
        assert "no retry from here" in outcome.detail

    def test_a_gate_that_prints_an_auth_error_is_still_a_gate_refusal(self, clone_with_origin: Path) -> None:
        """The gate's own words must not be mined for another kind's markers."""
        _install_pre_push_hook(clone_with_origin, 'echo "leak-gate: authentication failed in fixture" >&2\nexit 1\n')

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_REFUSED

    def test_a_credential_failure_is_its_own_kind(self, clone_with_origin: Path) -> None:
        blocked = subprocess.CompletedProcess(
            args=["git", "push"],
            returncode=128,
            stdout="",
            stderr="fatal: could not read Username for 'https://gitlab.com': terminal prompts disabled",
        )
        with patch("teatree.utils.git_forge.run_bounded_group", side_effect=_the_push_answers(blocked)):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.CREDENTIAL

    @pytest.mark.parametrize(
        "prepare",
        [
            pytest.param(lambda clone: run_git(clone, "checkout", "-q", "--detach", "HEAD"), id="detached-head"),
            pytest.param(lambda clone: run_git(clone, "remote", "remove", "origin"), id="no-such-remote"),
        ],
    )
    def test_a_repo_config_refusal_is_its_own_kind(
        self, clone_with_origin: Path, prepare: Callable[[Path], object]
    ) -> None:
        prepare(clone_with_origin)

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.CONFIG


class TestABranchThatDoesNotExistIsNeverTheGatesFault:
    """git resolves the refspec BEFORE it runs any hook, so the hook cannot be the reason."""

    def test_a_misspelled_branch_is_a_config_refusal_not_a_gate_refusal(self, clone_with_origin: Path) -> None:
        _install_pre_push_hook(clone_with_origin, "exit 0\n")

        outcome = push_branch(repo=clone_with_origin, branch="no-such-branch")

        assert not outcome.ok
        assert outcome.failure is PushFailure.CONFIG
        assert outcome.exit_code == PUSH_EXIT_CODES[PushFailure.CONFIG]
        assert "no-such-branch" in outcome.detail

    @pytest.mark.parametrize("spelling", ["HEAD", "refs/heads/feature", "feature"])
    def test_every_spelling_git_push_accepts_still_works(self, clone_with_origin: Path, spelling: str) -> None:
        """The refusal must catch a typo, never a legal way of naming the same branch."""
        outcome = push_branch(repo=clone_with_origin, branch=spelling)

        assert outcome.ok, outcome.detail
        assert outcome.branch == "feature"
        assert outcome.pushed_sha == run_git(clone_with_origin, "rev-parse", "HEAD")

    def test_the_push_is_never_attempted_for_an_unknown_branch(self, clone_with_origin: Path) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            push_branch(repo=clone_with_origin, branch="no-such-branch")

        assert recorder.commands == []


@pytest.fixture
def detached_ahead(clone_with_origin: Path) -> Path:
    """HEAD detached one commit past `feature`, that commit on no branch at all."""
    run_git(clone_with_origin, "checkout", "-q", "--detach", "HEAD")
    (clone_with_origin / "detached.txt").write_text("detached\n")
    run_git(clone_with_origin, "add", "detached.txt")
    run_git(clone_with_origin, "commit", "-q", "-m", "detached work")
    return clone_with_origin


class TestADetachedHeadIsPublishedOnlyUnderANamedBranch:
    """`--branch HEAD:<branch>` names the destination; nothing infers it, and nothing strands HEAD."""

    def test_a_directory_that_is_not_a_checkout_is_named_as_such(self, tmp_path: Path) -> None:
        workdir = tmp_path / "workdir"
        workdir.mkdir()

        outcome = push_branch(repo=workdir)

        assert outcome.failure is PushFailure.CONFIG
        assert f"'{workdir}' is not a git checkout" in outcome.detail
        assert "detached" not in outcome.detail

    @pytest.mark.parametrize(
        ("spelling", "destination"),
        [("HEAD:feature", "feature"), ("HEAD:topic", "topic"), ("HEAD:refs/heads/topic", "topic")],
    )
    def test_head_colon_a_branch_lands_the_detached_tip(
        self, detached_ahead: Path, spelling: str, destination: str
    ) -> None:
        run_git(detached_ahead, "push", "-q", "origin", "refs/heads/feature")
        branches_before = run_git(detached_ahead, "for-each-ref", "refs/heads")
        head = run_git(detached_ahead, "rev-parse", "HEAD")

        outcome = push_branch(repo=detached_ahead, branch=spelling)

        assert outcome.ok, outcome.detail
        assert outcome.branch == destination
        assert outcome.pushed_sha == head
        assert run_git(detached_ahead, "ls-remote", "origin", f"refs/heads/{destination}").split()[0] == head
        assert run_git(detached_ahead, "symbolic-ref", "-q", "HEAD", check=False) == ""
        assert run_git(detached_ahead, "for-each-ref", "refs/heads") == branches_before

    def test_a_branch_push_that_would_strand_detached_commits_is_refused(self, detached_ahead: Path) -> None:
        outcome = push_branch(repo=detached_ahead, branch="feature")

        assert outcome.failure is PushFailure.CONFIG
        assert "--branch HEAD:feature" in outcome.detail
        assert not run_git(detached_ahead, "ls-remote", "--heads", "origin")

    def test_a_detached_head_git_cannot_read_fails_closed(self, clone_with_origin: Path) -> None:
        (clone_with_origin / ".git" / "HEAD").write_text(f"{'1' * 40}\n")

        outcome = push_branch(repo=clone_with_origin, branch="feature")

        assert outcome.failure is PushFailure.CONFIG
        assert "could not be read" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")

    def test_a_worktree_detached_at_the_merge_base_still_pushes_its_branch(
        self, clone_with_origin: Path, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "worktree"
        run_git(clone_with_origin, "worktree", "add", "-q", "--detach", str(worktree), "main")

        outcome = push_branch(repo=worktree, branch="feature")

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == run_git(clone_with_origin, "rev-parse", "refs/heads/feature")

    def test_an_attached_checkout_pushes_a_branch_it_has_not_checked_out(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "branch", "-f", "salvage", "main")

        outcome = push_branch(repo=clone_with_origin, branch="salvage")

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == run_git(clone_with_origin, "rev-parse", "refs/heads/main")

    @pytest.mark.parametrize(("at", "suggested"), [("feature", True), ("main", False)])
    def test_a_detached_head_names_the_branch_sitting_on_it(
        self, clone_with_origin: Path, at: str, *, suggested: bool
    ) -> None:
        run_git(clone_with_origin, "checkout", "-q", "--detach", at)

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.CONFIG
        assert ("t3 push --branch feature" in outcome.detail) is suggested
        assert "--branch main" not in outcome.detail

    def test_a_rebase_in_progress_is_never_published(self, clone_with_origin: Path) -> None:
        run_git(clone_with_origin, "checkout", "-q", "-b", "other", "main")
        (clone_with_origin / "file.txt").write_text("other\n")
        run_git(clone_with_origin, "add", "file.txt")
        run_git(clone_with_origin, "commit", "-q", "-m", "other")
        run_git(clone_with_origin, "checkout", "-q", "feature")
        run_git(clone_with_origin, "rebase", "other", check=False)

        outcome = push_branch(repo=clone_with_origin, branch="HEAD:feature")

        assert outcome.failure is PushFailure.CONFIG
        assert "rebase" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", "origin")

    @pytest.mark.parametrize("spelling", [":feature", "+HEAD:feature", "other:feature", "HEAD:", "HEAD:HEAD"])
    def test_a_delete_force_or_rename_refspec_is_refused_before_any_push(
        self, clone_with_origin: Path, spelling: str
    ) -> None:
        recorder = _RecordingRun()

        with patch("teatree.utils.git_forge.run_bounded_group", recorder):
            outcome = push_branch(repo=clone_with_origin, branch=spelling)

        assert outcome.failure is PushFailure.CONFIG
        assert "HEAD:<branch>" in outcome.detail
        assert recorder.commands == []

    def test_a_lease_on_head_without_a_tracking_ref_never_overwrites(self, detached_ahead: Path) -> None:
        run_git(detached_ahead, "push", "-q", "origin", "refs/heads/feature")
        run_git(detached_ahead, "update-ref", "-d", "refs/remotes/origin/feature")
        remote_before = run_git(detached_ahead, "ls-remote", "origin", "refs/heads/feature")

        outcome = push_branch(repo=detached_ahead, branch="HEAD:feature", force_with_lease=True)

        assert not outcome.ok
        assert run_git(detached_ahead, "ls-remote", "origin", "refs/heads/feature") == remote_before


class TestATagSharingABranchsNameCannotBeResolvedForIt:
    """One ref form throughout, so no lookup can answer the tag where the branch was meant.

    A tag named after the branch makes every bare spelling ambiguous at once:
    `rev-parse --abbrev-ref HEAD` answers `heads/feature`, `rev-parse feature`
    answers the TAG's sha, and `push origin feature` refuses the refspec before any
    hook runs.
    """

    @pytest.fixture
    def shadowed(self, clone_with_origin: Path) -> Path:
        """A clone whose `feature` branch is shadowed by a `feature` tag at an EARLIER sha."""
        run_git(clone_with_origin, "tag", "feature", "HEAD")
        (clone_with_origin / "more.txt").write_text("more\n")
        run_git(clone_with_origin, "add", "more.txt")
        run_git(clone_with_origin, "commit", "-q", "-m", "more")
        return clone_with_origin

    def test_the_auto_detected_branch_is_not_refused_as_a_typo(self, shadowed: Path) -> None:
        outcome = push_branch(repo=shadowed)

        assert outcome.ok, outcome.detail
        assert outcome.branch == "feature"
        assert outcome.pushed_sha == run_git(shadowed, "rev-parse", "refs/heads/feature")

    def test_an_explicit_branch_is_not_blamed_on_the_pre_push_gate(self, shadowed: Path) -> None:
        _install_pre_push_hook(shadowed, "exit 0\n")

        outcome = push_branch(repo=shadowed, branch="feature")

        assert outcome.ok, outcome.detail
        assert outcome.failure is PushFailure.NONE
        assert outcome.pushed_sha == run_git(shadowed, "rev-parse", "refs/heads/feature")

    @pytest.mark.parametrize("spelling", ["", "HEAD:feature"])
    def test_the_tags_sha_is_never_what_lands(self, shadowed: Path, spelling: str) -> None:
        """The tag is the earlier commit, so reading it would push — or verify — the wrong sha."""
        outcome = push_branch(repo=shadowed, branch=spelling)

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha != run_git(shadowed, "rev-parse", "refs/tags/feature")

    @pytest.mark.parametrize("spelling", ["feature", "HEAD:feature"])
    def test_no_git_call_names_the_branch_in_its_bare_form(self, shadowed: Path, spelling: str) -> None:
        """The grep-proof half: a bare name left anywhere is a lookup a tag can answer."""
        push_spy = _SpyingRun(git_forge.run_bounded_group)
        git_spy = _SpyingRun(git_run.run_allowed_to_fail)

        with (
            patch.object(git_forge, "run_bounded_group", push_spy),
            patch.object(git_run, "run_allowed_to_fail", git_spy),
        ):
            outcome = push_branch(repo=shadowed, branch=spelling)

        assert outcome.ok, outcome.detail
        assert [cmd for spy in (push_spy, git_spy) for cmd in spy.commands if "feature" in cmd] == []


class TestAPushUrlIsWhereThePushActuallyGoes:
    """`remote.<name>.pushurl` divorces the push target from the fetch url."""

    def test_a_credential_in_the_push_url_is_refused_too(self, clone_with_origin: Path) -> None:
        run_git(
            clone_with_origin,
            "config",
            "remote.origin.pushurl",
            f"https://{FAKE_TOKEN}@github.example.invalid/acme/app.git",
        )

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.CONFIG
        assert "embeds a credential" in outcome.detail
        assert FAKE_TOKEN not in outcome.detail

    def test_the_push_url_is_the_endpoint_read_back(self, clone_with_origin: Path, tmp_path: Path) -> None:
        """Verifying against the fetch url would confirm a ref the push never touched."""
        elsewhere = make_git_repo(tmp_path / "elsewhere.git", bare=True)
        run_git(clone_with_origin, "config", "remote.origin.pushurl", str(elsewhere))

        outcome = push_branch(repo=clone_with_origin)

        assert outcome.ok, outcome.detail
        assert (
            outcome.pushed_sha
            == run_git(clone_with_origin, "ls-remote", str(elsewhere), "refs/heads/feature").split()[0]
        )
        assert not run_git(clone_with_origin, "ls-remote", "--heads", str(tmp_path / "origin.git"))

    def test_a_read_back_git_would_send_elsewhere_than_the_push_confirms_nothing(
        self, clone_with_origin: Path, tmp_path: Path
    ) -> None:
        origin, elsewhere = str(tmp_path / "origin.git"), str(make_git_repo(tmp_path / "elsewhere.git", bare=True))
        run_git(clone_with_origin, "push", "-q", elsewhere, "feature")
        run_git(clone_with_origin, "config", f"url.{elsewhere}.insteadOf", origin)
        run_git(clone_with_origin, "config", f"url.{origin}.pushInsteadOf", origin)

        observed = ObservedRemoteRef.observe(
            ForgeGit(str(clone_with_origin)), branch=BranchRef("feature"), env=dict(os.environ)
        )

        assert not observed.reachable

    def test_without_a_pushurl_the_remotes_own_config_still_applies(self, clone_with_origin: Path) -> None:
        """Reading a raw url would silently drop the `uploadpack` / `proxy` the push honours."""
        run_git(clone_with_origin, "config", "remote.origin.uploadpack", "/nonexistent-upload-pack")

        outcome = push_branch(repo=clone_with_origin)

        assert not outcome.ok
        assert outcome.failure is PushFailure.TRANSPORT
        assert "could not be listed" in outcome.detail
        assert not run_git(clone_with_origin, "ls-remote", "--heads", str(clone_with_origin.parent / "origin.git"))


class TestEveryFailureKindIsActionable:
    def test_every_kind_has_an_exit_code(self) -> None:
        assert set(PUSH_EXIT_CODES) == set(PushFailure)

    def test_only_success_maps_to_zero(self) -> None:
        zeros = [failure for failure, code in PUSH_EXIT_CODES.items() if code == 0]
        assert zeros == [PushFailure.NONE]


class TestBotOwnedPush:
    def test_factory_push_refuses_before_git_when_the_bot_gate_fails(
        self, clone_with_origin: Path, listed_remote: MagicMock
    ) -> None:
        run_git(clone_with_origin, "remote", "set-url", "origin", "https://gitlab.com/build-bot/engine.git")
        credential = ForgeCredential(token=FAKE_GITLAB_TOKEN, source=CredentialSource.OVERLAY_ROUTE)
        with (
            patch.object(forge_push, "resolve_forge_credential", return_value=credential),
            patch("teatree.core.push.new_commit_gate.bot_push_error", return_value="bot identity mismatch") as guard,
            patch("teatree.utils.git_forge.run_bounded_group") as push,
        ):
            outcome = push_branch(repo=clone_with_origin)

        assert outcome.failure is PushFailure.GATE_REFUSED
        assert "bot identity mismatch" in outcome.detail
        assert guard.call_args.kwargs["token"] == FAKE_GITLAB_TOKEN
        push.assert_not_called()
