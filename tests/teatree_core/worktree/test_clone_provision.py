"""Tests for teatree.core.worktree.clone_provision — materialising an absent source clone.

Real git throughout (a local path IS a clonable remote), so the clone that
provisioning would consume is the clone these tests assert on.
"""

import logging
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from teatree.core.worktree.clone_provision import (
    CloneFailure,
    CloneRefusedError,
    clone_or_refuse,
    ensure_clone,
    ensure_clone_or_refuse,
    fetch_or_refuse,
)
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.utils.git_read_lane import ISOLATED_CONFIG, GitHubReadLane
from teatree.utils.git_run import NON_INTERACTIVE_GIT_ENV
from teatree.utils.run import TimeoutExpired
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import StubOverlay, bind_hooks


class _StubProvisioning:
    def __init__(self, urls: dict[str, str], projects: dict[str, str]) -> None:
        self._urls = urls
        self._projects = projects

    def repo_clone_url(self, repo_name: str) -> str:
        return self._urls.get(repo_name, "")

    def repo_project_paths(self) -> dict[str, str]:
        return self._projects


class _StubOverlay(StubOverlay):
    """Minimal stand-in for the hooks ``ensure_clone`` reads off an overlay: the remote, and the project a name is."""

    def __init__(self, urls: dict[str, str], projects: dict[str, str] | None = None) -> None:
        super().__init__()
        bind_hooks(self, _StubProvisioning(urls, projects or {}))


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    origin = make_git_repo(tmp_path / "remote" / "backend")
    (origin / "README.md").write_text("backend\n", encoding="utf-8")
    run_git(origin, "add", "README.md")
    run_git(origin, "commit", "-q", "-m", "readme")
    return origin


class TestEnsureCloneWithNoLocalClone:
    def test_clones_from_the_overlay_declared_remote(self, tmp_path: Path, remote: Path) -> None:
        clone_root = tmp_path / "workspace"
        clone_root.mkdir()

        result = ensure_clone(clone_root, "backend", _StubOverlay({"backend": str(remote)}))

        assert result == clone_root / "backend"
        assert (result / ".git").is_dir()
        assert (result / "README.md").read_text(encoding="utf-8") == "backend\n"

    def test_clones_into_a_not_yet_existing_clone_root(self, tmp_path: Path, remote: Path) -> None:
        """A fresh runtime's clone root is an empty volume that nothing created yet."""
        clone_root = tmp_path / "never-created"

        result = ensure_clone(clone_root, "backend", _StubOverlay({"backend": str(remote)}))

        assert result == clone_root / "backend"
        assert (result / ".git").is_dir()

    def test_slug_repo_name_lands_at_the_namespaced_path(self, tmp_path: Path, remote: Path) -> None:
        clone_root = tmp_path / "workspace"

        result = ensure_clone(clone_root, "acme/backend", _StubOverlay({"acme/backend": str(remote)}))

        assert result == clone_root / "acme" / "backend"
        assert (result / ".git").is_dir()

    def test_returns_none_when_the_overlay_declares_no_remote(self, tmp_path: Path) -> None:
        clone_root = tmp_path / "workspace"
        clone_root.mkdir()

        assert ensure_clone(clone_root, "backend", _StubOverlay({})) is None

    def test_returns_none_with_no_overlay_at_all(self, tmp_path: Path) -> None:
        clone_root = tmp_path / "workspace"
        clone_root.mkdir()

        assert ensure_clone(clone_root, "backend", None) is None

    def test_returns_none_when_the_clone_fails(self, tmp_path: Path) -> None:
        clone_root = tmp_path / "workspace"
        clone_root.mkdir()

        result = ensure_clone(clone_root, "backend", _StubOverlay({"backend": str(tmp_path / "nowhere")}))

        assert result is None

    def test_refuses_to_clone_over_an_existing_non_checkout(self, tmp_path: Path, remote: Path) -> None:
        """A partial tree from an interrupted clone is reported, never silently removed."""
        clone_root = tmp_path / "workspace"
        (clone_root / "backend").mkdir(parents=True)
        (clone_root / "backend" / "leftover").write_text("x", encoding="utf-8")

        assert ensure_clone(clone_root, "backend", _StubOverlay({"backend": str(remote)})) is None
        assert (clone_root / "backend" / "leftover").is_file()


class TestEnsureCloneWithAnExistingClone:
    def test_returns_the_existing_clone_without_cloning(self, tmp_path: Path) -> None:
        clone_root = tmp_path / "workspace"
        existing = make_git_repo(clone_root / "backend")
        marker = existing / "local-only.txt"
        marker.write_text("untouched", encoding="utf-8")

        overlay = _StubOverlay({"backend": "https://example.invalid/backend.git"})
        result = ensure_clone(clone_root, "backend", overlay)

        assert result == existing
        assert marker.read_text(encoding="utf-8") == "untouched"

    def test_finds_a_namespaced_clone_by_basename(self, tmp_path: Path) -> None:
        clone_root = tmp_path / "workspace"
        existing = make_git_repo(clone_root / "acme" / "backend")

        overlay = _StubOverlay({"backend": "https://example.invalid/backend.git"})

        assert ensure_clone(clone_root, "backend", overlay) == existing


class TestAClonedNameTheOverlayMapsToAProject:
    _PROJECT = "acme/backend"

    def overlay(self) -> _StubOverlay:
        return _StubOverlay({"backend": "https://example.invalid/backend.git"}, {"backend": self._PROJECT})

    def held(self, clone_root: Path, project: str) -> Path:
        existing = make_git_repo(clone_root / "backend")
        run_git(existing, "remote", "add", "origin", f"https://gitlab.com/{project}.git")
        return existing

    def test_another_projects_clone_under_the_name_is_refused_naming_it(self, tmp_path: Path) -> None:
        stranger = self.held(tmp_path, "acme/frontend")

        with pytest.raises(CloneRefusedError, match=f"another project's clone: {stranger}") as refused:
            ensure_clone_or_refuse(tmp_path, "backend", self.overlay())

        assert refused.value.failure is CloneFailure.TAKEN

    def test_provisioning_gets_no_clone_from_another_projects_checkout(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        stranger = self.held(tmp_path, "acme/frontend")

        with caplog.at_level(logging.WARNING, logger="teatree.core.worktree.clone_provision"):
            assert ensure_clone(tmp_path, "backend", self.overlay()) is None
        assert f"another project's clone: {stranger}" in caplog.text

    def test_the_projects_own_clone_is_used_with_no_remote_to_clone_from(self, tmp_path: Path) -> None:
        own = self.held(tmp_path, self._PROJECT)

        assert ensure_clone_or_refuse(tmp_path, "backend", _StubOverlay({}, {"backend": self._PROJECT})) == own


class TestCloneOrRefuse:
    def test_a_failed_clone_names_why_it_failed(self, tmp_path: Path) -> None:
        refusals = {
            "fatal: Authentication failed for 'https://gitlab.com/x/y.git/'": CloneFailure.AUTH,
            "fatal: could not read Username for 'https://gitlab.com': terminal prompts disabled": (
                CloneFailure.NO_CREDENTIAL
            ),
            "fatal: unable to access 'https://gitlab.com/x/y.git/': Could not resolve host: gitlab.com": (
                CloneFailure.NETWORK
            ),
            "fatal: write error: No space left on device": CloneFailure.DISK,
            "fatal: repository 'https://gitlab.com/x/y.git/' not found": CloneFailure.NOT_FOUND,
            "fatal: unable to access 'https://gitlab.com/x/y.git/': The requested URL returned error: 404": (
                CloneFailure.NOT_FOUND
            ),
            "fatal: 'file:///nowhere' does not appear to be a git repository": CloneFailure.NOT_FOUND,
            "fatal: repository 'file:///nowhere' does not exist": CloneFailure.OTHER,
        }
        for stderr, expected in refusals.items():
            failed = CompletedProcess([], 128, "", stderr)
            with (
                patch("teatree.core.worktree.clone_provision.run_allowed_to_fail", return_value=failed),
                pytest.raises(CloneRefusedError) as raised,
            ):
                clone_or_refuse(tmp_path / "ws", "backend", "https://gitlab.com/x/y.git")
            assert raised.value.failure is expected, stderr
            assert stderr in str(raised.value)

    def test_a_clone_past_its_time_limit_is_a_timeout_refusal(self, tmp_path: Path) -> None:
        with (
            patch("teatree.core.worktree.clone_provision.run_allowed_to_fail", side_effect=TimeoutExpired("git", 5.0)),
            pytest.raises(CloneRefusedError) as raised,
        ):
            clone_or_refuse(tmp_path / "ws", "backend", "https://gitlab.com/x/y.git", timeout=5.0)

        assert raised.value.failure is CloneFailure.TIMEOUT

    def test_the_credential_env_and_the_time_limit_reach_git(self, tmp_path: Path, remote: Path) -> None:
        with patch(
            "teatree.core.worktree.clone_provision.run_allowed_to_fail", return_value=CompletedProcess([], 0, "", "")
        ) as run:
            clone_or_refuse(tmp_path / "ws", "backend", str(remote), env={"GITLAB_TOKEN": "t"}, timeout=7.0)

        assert (run.call_args.kwargs["env"], run.call_args.kwargs["timeout"]) == ({"GITLAB_TOKEN": "t"}, 7.0)

    @pytest.mark.parametrize(
        ("url", "root", "env", "laned"),
        [
            ("https://github.com/acme/widget.git", "ws", None, True),
            ("https://github.com/acme/widget.git", "elsewhere", None, False),
            ("https://github.com/acme/widget.git", "ws", {"PATH": "/bin"}, False),
            ("https://gitlab.com/acme/widget.git", "ws", None, False),
            ("https://someone@github.com/acme/widget.git", "ws", None, False),
        ],
        ids=["github into the clone root", "outside the clone root", "a caller env", "gitlab", "userinfo"],
    )
    def test_only_a_github_clone_into_the_clone_root_runs_in_the_read_lane(
        self, tmp_path: Path, url: str, root: str, env: dict[str, str] | None, *, laned: bool
    ) -> None:
        with (
            patch("teatree.core.worktree.clone_provision.clone_root", return_value=tmp_path / root),
            patch(
                "teatree.core.worktree.clone_provision.run_allowed_to_fail",
                return_value=CompletedProcess([], 0, "", ""),
            ) as run,
        ):
            clone_or_refuse(tmp_path / "ws", "widget", url, env=env)

        argv, given = run.call_args.args[0], run.call_args.kwargs["env"]
        lane = GitHubReadLane()
        assert argv == [
            "git",
            *(lane.options() if laned else ()),
            "clone",
            "--quiet",
            url,
            str(tmp_path / "ws" / "widget"),
        ]
        assert (given is not None and (ISOLATED_CONFIG | NON_INTERACTIVE_GIT_ENV).items() <= given.items()) is laned

    def test_an_existing_clone_is_returned_without_running_git(self, tmp_path: Path, remote: Path) -> None:
        clone_root = tmp_path / "ws"
        first = clone_or_refuse(clone_root, "backend", str(remote))

        with patch("teatree.core.worktree.clone_provision.run_allowed_to_fail") as run:
            assert clone_or_refuse(clone_root, "backend", str(remote)) == first

        run.assert_not_called()


class TestTheReadLane:
    def test_a_lane_clone_and_fetch_run_git_non_interactively_without_inherited_git_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
        url = "https://github.com/acme/widget.git"
        with (
            patch("teatree.core.worktree.clone_provision.clone_root", return_value=tmp_path / "ws"),
            patch(
                "teatree.core.worktree.clone_provision.run_allowed_to_fail",
                return_value=CompletedProcess([], 0, "", ""),
            ) as run,
        ):
            clone = clone_or_refuse(tmp_path / "ws", "widget", url)
            fetch_or_refuse(clone, "widget", url)

        given = [call.kwargs["env"] for call in run.call_args_list]
        assert len(given) == 2
        assert not any("GIT_DIR" in env for env in given)
        assert all(NON_INTERACTIVE_GIT_ENV.items() <= env.items() for env in given)


class TestARepositoryNameStaysInsideTheCloneRoot:
    @pytest.mark.parametrize("name", ["/tmp/elsewhere", "../outside", "group/../../outside", "~/outside", "~"])
    def test_a_name_leaving_the_clone_root_is_refused_and_nothing_is_cloned(
        self, tmp_path: Path, remote: Path, name: str
    ) -> None:
        clone_root = tmp_path / "ws"

        with (
            patch("teatree.core.worktree.clone_provision.run_allowed_to_fail") as run,
            pytest.raises(CloneRefusedError) as raised,
        ):
            clone_or_refuse(clone_root, name, str(remote))

        assert raised.value.failure is CloneFailure.OUTSIDE_ROOT
        run.assert_not_called()

    def test_a_link_inside_the_root_that_points_outside_it_is_never_cloned_through(
        self, tmp_path: Path, remote: Path
    ) -> None:
        clone_root = tmp_path / "ws"
        clone_root.mkdir()
        (clone_root / "group").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

        with pytest.raises(CloneRefusedError) as raised:
            clone_or_refuse(clone_root, "group/backend", str(remote))

        assert raised.value.failure is CloneFailure.OUTSIDE_ROOT
        assert not (tmp_path / "elsewhere").exists()

    def test_an_existing_clone_outside_the_root_is_never_found(self, tmp_path: Path) -> None:
        outside = make_git_repo(tmp_path / "outside")
        clone_root = tmp_path / "ws"
        clone_root.mkdir()
        (clone_root / "linked").symlink_to(outside, target_is_directory=True)

        found = {name: find_clone_path(clone_root, name) for name in (str(outside), "../outside", "~/x", "linked")}

        assert found == dict.fromkeys(found)
