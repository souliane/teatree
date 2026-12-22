"""The single tri-state open-PR probe the orphan, teardown, and fast-push gates share.

The whole point of unifying the three hand-rolled probes is that FOUND / NONE /
UNKNOWN survive the merge exactly — a fail-closed gate must still see "probe failed"
apart from "no PR". These tests pin all three outcomes at the probe seam and pin
both collapse mappers, so a future edit that quietly folds UNKNOWN into NONE (the
safety regression the fork was guarding against) turns them red.

Real git repos under ``tmp_path`` carry the forge ``origin`` so the remote sniff is
exercised for real; only the GitLab HTTP read (the unstoppable network external) is faked.
"""

from pathlib import Path

import pytest

from teatree.core import forge_pr_probe
from teatree.core.forge_pr_probe import PrProbe, PrProbeOutcome, find_open_pr_for_branch, gitlab_cli_env, probe_open_pr
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from tests._git_repo import make_git_repo, run_git

_MR_URL = "https://gitlab.com/acme/widgets/-/merge_requests/7"
_GITLAB_REMOTE = "https://gitlab.com/acme/widgets.git"
_GITHUB_REMOTE = "git@github.com:acme/widgets.git"


@pytest.fixture(autouse=True)
def _routed_gitlab_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_pr_probe,
        "resolve_repo_token",
        lambda *_a, **_k: ForgeTokenResolution(
            "gitlab_token", "owner", ForgeTokenState.TOKEN, token="routed-owner-token"
        ),
    )


def _repo(tmp_path: Path, *, remote: str) -> Path:
    """A real git repo (born on ``main``) carrying the forge *remote* as ``origin``.

    A real checkout is needed because :func:`find_open_pr_for_branch` sniffs the
    forge from ``git remote get-url origin``.
    """
    repo = make_git_repo(tmp_path / "clone")
    if remote:
        run_git(repo, "remote", "add", "origin", remote)
    return repo


def _fake_forge_http(monkeypatch: pytest.MonkeyPatch, answer: str | None) -> list[tuple[str, str]]:
    """Fake the code host's open-PR read, recording what it was asked."""
    asked: list[tuple[str, str]] = []

    def _read(repo_dir: object, branch: str) -> str | None:
        asked.append((str(repo_dir), branch))
        return answer

    monkeypatch.setattr(forge_pr_probe, "_open_pr_url", _read)
    return asked


class TestPrProbeMappers:
    """The two collapse mappers each caller uses to keep its own posture."""

    def test_url_or_empty_collapses_none_and_unknown(self) -> None:
        assert PrProbe.found(_MR_URL).url_or_empty() == _MR_URL
        assert PrProbe.none().url_or_empty() == ""
        assert PrProbe.unknown().url_or_empty() == ""

    def test_url_or_none_on_unknown_keeps_them_apart(self) -> None:
        assert PrProbe.found(_MR_URL).url_or_none_on_unknown() == _MR_URL
        assert PrProbe.none().url_or_none_on_unknown() == ""
        assert PrProbe.unknown().url_or_none_on_unknown() is None

    def test_outcome_predicates(self) -> None:
        assert PrProbe.found(_MR_URL).is_found
        assert not PrProbe.none().is_found
        assert PrProbe.unknown().is_unknown
        assert not PrProbe.found(_MR_URL).is_unknown


class TestFindOpenPrForBranch:
    """The sniffing entry: found / none / unknown across the recognised remotes and both fail modes."""

    @pytest.mark.parametrize("remote", [_GITLAB_REMOTE, _GITHUB_REMOTE])
    def test_either_forge_is_asked_through_its_code_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str
    ) -> None:
        repo = _repo(tmp_path, remote=remote)
        asked = _fake_forge_http(monkeypatch, _MR_URL)
        probe = find_open_pr_for_branch(repo, "feature")
        assert probe.outcome is PrProbeOutcome.FOUND
        assert probe.url == _MR_URL
        assert asked == [(str(repo), "feature")]

    def test_no_forge_remote_is_none_without_probing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = _repo(tmp_path, remote="git@git.example.org:acme/widgets.git")
        asked = _fake_forge_http(monkeypatch, _MR_URL)
        assert find_open_pr_for_branch(repo, "feature").outcome is PrProbeOutcome.NONE
        assert asked == []

    def test_empty_branch_is_unknown_without_probing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = _repo(tmp_path, remote=_GITLAB_REMOTE)
        asked = _fake_forge_http(monkeypatch, _MR_URL)
        assert find_open_pr_for_branch(repo, "").outcome is PrProbeOutcome.UNKNOWN
        assert asked == []

    def test_an_unreadable_repo_is_unknown_not_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A repo whose remote cannot be READ (not a git repo, no origin, a
        # corrupted .git) must not be confused with a readable repo pointing at
        # an unrecognised host — the former has a PR to protect and no way to
        # ask, the latter genuinely has none. Collapsing them onto NONE told a
        # fail-closed teardown gate "nothing to protect" on a repo it could not
        # even read.
        not_a_repo = tmp_path / "not-a-repo"
        not_a_repo.mkdir()
        asked = _fake_forge_http(monkeypatch, _MR_URL)
        assert find_open_pr_for_branch(not_a_repo, "feature").outcome is PrProbeOutcome.UNKNOWN
        assert asked == []


class TestProbeRunsWithTheWriterCredential:
    """The probe authenticates with the same token the writer path uses."""

    def test_gitlab_env_extends_rather_than_replaces_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOME_AMBIENT_VAR", "kept")

        env = gitlab_cli_env()

        assert env is not None
        assert env["GITLAB_TOKEN"] == "routed-owner-token"
        assert env["SOME_AMBIENT_VAR"] == "kept"

    @pytest.mark.parametrize("state", [ForgeTokenState.UNSET, ForgeTokenState.UNREADABLE])
    def test_gitlab_env_fails_closed_without_a_db_routed_token(
        self, state: ForgeTokenState, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            forge_pr_probe,
            "resolve_repo_token",
            lambda *_a, **_k: ForgeTokenResolution("gitlab_token", "owner", state),
        )
        monkeypatch.setenv("GITLAB_TOKEN", "hostile-ambient")
        monkeypatch.setenv("GLAB_CONFIG_DIR", "/hostile/stored-glab-login")

        assert gitlab_cli_env("/repo") is None

    def test_gitlab_env_uses_only_the_db_route_and_scrubs_github(self, monkeypatch: pytest.MonkeyPatch) -> None:
        requested: list[str] = []

        def _resolve(*_args: object, credential: str) -> ForgeTokenResolution:
            requested.append(credential)
            return ForgeTokenResolution(
                "gitlab_token", "owner", ForgeTokenState.TOKEN, token="db-gitlab", route_source="overlay-db"
            )

        monkeypatch.setattr(forge_pr_probe, "resolve_repo_token", _resolve)
        monkeypatch.setenv("GITLAB_TOKEN", "hostile-ambient")
        monkeypatch.setenv("GH_TOKEN", "hostile-gh")
        monkeypatch.setenv("GITHUB_TOKEN", "hostile-github")
        monkeypatch.setenv("GLAB_CONFIG_DIR", "/hostile/stored-glab-login")

        env = gitlab_cli_env("/repo")

        assert requested == ["gitlab_token"]
        assert env is not None
        assert env["GITLAB_TOKEN"] == "db-gitlab"
        assert "GH_TOKEN" not in env
        assert "GITHUB_TOKEN" not in env
        assert "GLAB_CONFIG_DIR" not in env


class TestTheGitlabArmAnswersItsFullTriState:
    """The GitLab arm reads over HTTP, so it answers FOUND / NONE / UNKNOWN on any box."""

    def test_found(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = _fake_forge_http(monkeypatch, _MR_URL)

        probe = probe_open_pr(tmp_path, "feature")

        assert probe.outcome is PrProbeOutcome.FOUND
        assert probe.url == _MR_URL
        assert asked == [(str(tmp_path), "feature")]

    def test_absence_is_none_not_unknown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _fake_forge_http(monkeypatch, "")

        assert probe_open_pr(tmp_path, "feature").outcome is PrProbeOutcome.NONE

    def test_an_unanswerable_read_stays_unknown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _fake_forge_http(monkeypatch, None)

        assert probe_open_pr(tmp_path, "feature").outcome is PrProbeOutcome.UNKNOWN

    def test_a_backend_that_cannot_be_built_is_unknown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The probe runs inside a git pre-push hook — it must never raise into one."""

        def _explode(_repo_dir: object, _branch: str) -> str | None:
            message = "backend unavailable"
            raise RuntimeError(message)

        monkeypatch.setattr(forge_pr_probe, "_open_pr_url", _explode)

        assert probe_open_pr(tmp_path, "feature").outcome is PrProbeOutcome.UNKNOWN
