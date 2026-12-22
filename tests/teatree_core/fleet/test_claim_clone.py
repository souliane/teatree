"""The claim makes its own clone when the fleet repo has none, and names why when it cannot.

The overlay declares the remote (``repo_clone_url``), the credential comes from the routed token, and a
``url.<local>.insteadOf`` rule stands in for the forge so the clone is real git against a local repository.
"""

from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.fleet import wire as fleet_claim_wire
from teatree.core.models import KnownIssue
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests._test_home import home_under

_ISSUE = "https://gitlab.com/souliane/teatree/-/issues/7"
_CLONE_URL = "https://gitlab.com/souliane/teatree.git"
_TOKEN = "routed-clone-token"


class _Provisioning:
    def __init__(self, url: str) -> None:
        self._url = url

    def repo_clone_url(self, repo_name: str) -> str:
        return self._url if repo_name == "teatree" else ""


class _Overlay(StubOverlay):
    def __init__(self, url: str) -> None:
        super().__init__()
        bind_hooks(self, _Provisioning(url))


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A local repository an ``insteadOf`` rule puts behind ``https://gitlab.com/teatree.git``."""
    origin = make_git_repo(tmp_path / "forge" / "souliane" / "teatree.git")
    (origin / "README.md").write_text("teatree\n", encoding="utf-8")
    run_git(origin, "add", "README.md")
    run_git(origin, "commit", "-q", "-m", "readme")
    home = home_under(tmp_path)
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/forge/"]\n\tinsteadOf = https://gitlab.com/\n', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FACTORY_SRC_DIR", raising=False)
    return origin


@pytest.fixture
def forge_origin_hosts_the_issue():
    """``git remote get-url`` shows the rewritten file URL, which no slug check can read."""
    with patch.object(fleet_claim_wire, "_origin_hosts_issue", return_value=True):
        yield


@pytest.fixture
def clone_root(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    with patch.object(fleet_claim_wire, "clone_root", return_value=root):
        yield root


def _declared(url: str):
    return patch.object(fleet_claim_wire, "get_overlay_for_url", return_value=_Overlay(url))


def _routed():
    routed = ForgeTokenResolution("gitlab_token", "acme", ForgeTokenState.TOKEN, token=_TOKEN)
    return patch.object(fleet_claim_wire, "resolve_url_token", return_value=routed)


@pytest.mark.usefixtures("forge")
class TestAClaimWithNoCloneMakesIt:
    @pytest.mark.usefixtures("forge_origin_hosts_the_issue")
    def test_the_clone_is_created_where_the_resolution_order_expects_it(self, clone_root: Path) -> None:
        with _declared(_CLONE_URL), _routed():
            repo = fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True)

        assert repo == str(clone_root / "teatree")
        assert (clone_root / "teatree" / "README.md").read_text(encoding="utf-8") == "teatree\n"

    @pytest.mark.usefixtures("forge_origin_hosts_the_issue")
    def test_a_second_claim_finds_the_clone_and_does_not_clone_again(self, clone_root: Path) -> None:
        with _declared(_CLONE_URL), _routed():
            first = fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True)
            with patch("teatree.core.worktree.clone_provision.run_allowed_to_fail") as git_run:
                second = fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True)

        assert first == second == str(clone_root / "teatree")
        git_run.assert_not_called()

    def test_the_routed_token_reaches_git_as_the_forges_env(self, clone_root: Path) -> None:
        real_git = CompletedProcess([], 0, "", "")
        with (
            _declared(_CLONE_URL),
            _routed(),
            patch("teatree.core.worktree.clone_provision.run_allowed_to_fail", return_value=real_git) as git_run,
        ):
            fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True)

        env = git_run.call_args.kwargs["env"]
        assert env["GITLAB_TOKEN"] == _TOKEN
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert git_run.call_args.kwargs["timeout"] == fleet_claim_wire.CLAIM_CLONE_TIMEOUT_SECONDS

    def test_the_heartbeat_and_the_fence_never_clone(self, clone_root: Path) -> None:
        with _declared(_CLONE_URL), _routed():
            assert fleet_claim_wire.resolve_claim_repo(_ISSUE) == ""

        assert not (clone_root / "teatree").exists()

    def test_a_repo_whose_overlay_declares_no_remote_is_not_cloned(self, clone_root: Path) -> None:
        with _declared(""), _routed():
            assert fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True) == ""

        assert not clone_root.exists()


@pytest.mark.usefixtures("forge", "clone_root")
class TestTheCentralInstallsOwnCheckoutIsNeverTheClone:
    def test_a_t3_repo_without_a_remote_is_refused_and_nothing_is_cloned_into_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = make_git_repo(tmp_path / "src")
        monkeypatch.setenv("FACTORY_SRC_DIR", str(src))

        with _declared(""), _routed():
            assert fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True) == ""

        assert sorted(path.name for path in src.iterdir()) == [".git"]

    def test_a_remote_declared_clones_beside_the_workspace_not_into_t3_repo(
        self, tmp_path: Path, clone_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = make_git_repo(tmp_path / "src")
        monkeypatch.setenv("FACTORY_SRC_DIR", str(src))

        with _declared(_CLONE_URL), _routed():
            fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True)

        assert (clone_root / "teatree" / "README.md").is_file()
        assert sorted(path.name for path in src.iterdir()) == [".git"]

    def test_a_t3_repo_whose_origin_hosts_the_issue_is_used_without_cloning(
        self, tmp_path: Path, clone_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain_home = tmp_path / "plain-home"
        plain_home.mkdir()
        monkeypatch.setenv("HOME", str(plain_home))
        src = make_git_repo(tmp_path / "src")
        run_git(src, "remote", "add", "origin", _CLONE_URL)
        monkeypatch.setenv("FACTORY_SRC_DIR", str(src))

        with _declared(_CLONE_URL), _routed():
            assert fleet_claim_wire.resolve_claim_repo(_ISSUE, create=True) == str(src)

        assert not clone_root.exists()


@pytest.mark.usefixtures("forge", "clone_root")
class TestAFailingCloneIsARefusalThatNamesTheCause(TestCase):
    def test_the_health_fault_names_the_cause_not_a_missing_clone(self) -> None:
        refused = CompletedProcess(
            [], 128, "", "fatal: Authentication failed for 'https://gitlab.com/souliane/teatree.git/'"
        )
        with (
            _declared(_CLONE_URL),
            _routed(),
            patch("teatree.core.worktree.clone_provision.run_allowed_to_fail", return_value=refused),
            patch("teatree.core.notify.notify_user"),
        ):
            assert fleet_claim_wire.acquire_issue_claim(_ISSUE) is None

        summary = KnownIssue.objects.get(kind="claim_refused").summary
        assert "clone of teatree" in summary
        assert "authentication was refused" in summary
        assert "Authentication failed" in summary
        assert "missing local clone" not in summary
        assert "Create the local clone" not in summary
