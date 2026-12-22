"""What a remote already holds is read from the remote itself, at the URL a push goes to, never from a tracking ref."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.hooks import remote_holds
from teatree.hooks.remote_holds import remote_holdings
from teatree.utils import git_forge
from teatree.utils.git_containment import keying, mirror
from teatree.utils.git_forge import ForgeGit
from tests._control_plane import enter_control_plane
from tests._repository_copies import FORGE_URL, serve_forge_address
from tests._test_home import home_under


def _git(cwd: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        [str(shutil.which("git")), *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    )
    return result.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(f"{name}\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path: Path) -> tuple[Path, Path, str]:
    """``(origin, work, tip)``: a work clone of an origin whose only branch is at ``tip``."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    tip = _commit(origin, "base")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    return origin, work, tip


class TestWhatTheRemoteListsIsWhatItHolds:
    def test_caller_token_reaches_remote_listing(
        self, clone: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin, work, tip = clone
        original = remote_holds.run_allowed_to_fail
        observed: list[dict[str, str]] = []

        def capture(*args: object, **kwargs: object) -> object:
            if "ls-remote" in args[0]:
                observed.append(kwargs["env"])
            return original(*args, **kwargs)

        monkeypatch.setattr(remote_holds, "run_allowed_to_fail", capture)
        monkeypatch.setattr(git_forge, "run_allowed_to_fail", capture)
        holdings = remote_holdings(
            work, remote_url=str(origin), remote_name="origin", env_override={"GH_TOKEN": "bot-key"}
        )

        assert holdings.tips == (tip,)
        assert len(observed) == 2
        assert all(env["GH_TOKEN"] == "bot-key" for env in observed)

    def test_every_head_the_remote_lists_that_this_clone_has(self, clone: tuple[Path, Path, str]) -> None:
        origin, work, tip = clone
        _git(origin, "checkout", "-q", "-b", "other")
        other = _commit(origin, "other")
        _git(work, "fetch", "-q", "origin")

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert holdings.listed
        assert set(holdings.tips) == {tip, other}

    def test_a_head_whose_commit_this_clone_never_fetched_is_fetched_and_held(
        self, clone: tuple[Path, Path, str]
    ) -> None:
        origin, work, tip = clone
        _git(origin, "checkout", "-q", "-b", "teammate")
        theirs = _commit(origin, "theirs")
        refs_before = _git(work, "for-each-ref")

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert holdings.listed
        assert set(holdings.tips) == {tip, theirs}
        assert _git(work, "cat-file", "-t", theirs) == "commit"
        assert _git(work, "for-each-ref") == refs_before, (
            "fetching the heads writes no ref a pusher could mistake for one"
        )
        assert not (work / ".git" / "FETCH_HEAD").exists()

    def test_caller_token_reaches_the_fetch_of_a_missing_head(
        self, clone: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin, work, _tip = clone
        _git(origin, "checkout", "-q", "-b", "teammate")
        _commit(origin, "theirs")
        original = remote_holds.run_allowed_to_fail
        observed: list[dict[str, str]] = []

        def capture(*args: object, **kwargs: object) -> object:
            if "fetch" in args[0]:
                observed.append(kwargs["env"])
            return original(*args, **kwargs)

        monkeypatch.setattr(remote_holds, "run_allowed_to_fail", capture)
        remote_holdings(work, remote_url=str(origin), remote_name="origin", env_override={"GH_TOKEN": "bot-key"})

        assert len(observed) == 1
        assert observed[0]["GH_TOKEN"] == "bot-key"

    def test_a_head_that_cannot_be_fetched_leaves_the_remote_unlisted(
        self, clone: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin, work, tip = clone
        _git(origin, "checkout", "-q", "-b", "teammate")
        _commit(origin, "theirs")
        original = remote_holds.run_allowed_to_fail

        def fetch_fails(*args: object, **kwargs: object) -> object:
            if "fetch" in args[0]:
                return subprocess.CompletedProcess(args[0], 128, stdout="", stderr="fatal: transfer failed")
            return original(*args, **kwargs)

        monkeypatch.setattr(remote_holds, "run_allowed_to_fail", fetch_fails)

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert not holdings.listed
        assert holdings.tips == (tip,)
        assert "could not fetch 1 of the 2 heads" in holdings.reason
        assert "nothing was pushed" in holdings.refusal

    def test_a_head_deleted_after_the_listing_does_not_keep_the_live_heads_out(
        self, clone: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        origin, work, tip = clone
        _git(origin, "checkout", "-q", "-b", "teammate")
        theirs = _commit(origin, "theirs")
        _git(origin, "checkout", "-q", "-b", "merged", "main")
        _commit(origin, "merged")
        _git(origin, "checkout", "-q", "main")
        original = remote_holds.run_allowed_to_fail
        listings: list[str] = []

        def merged_after_the_listing(*args: object, **kwargs: object) -> object:
            result = original(*args, **kwargs)
            if "--heads" in args[0] and not listings:
                listings.append("merged")
                _git(origin, "branch", "-q", "-D", "merged")
                _git(origin, "reflog", "expire", "--expire=now", "--all")
                _git(origin, "gc", "-q", "--prune=now")
            return result

        monkeypatch.setattr(remote_holds, "run_allowed_to_fail", merged_after_the_listing)

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert holdings.listed
        assert set(holdings.tips) == {tip, theirs}
        assert _git(work, "cat-file", "-t", theirs) == "commit"

    def test_the_sha_git_reported_for_the_ref_is_added(self, clone: tuple[Path, Path, str]) -> None:
        origin, work, tip = clone
        local = _commit(work, "local")
        _git(work, "branch", "feature")

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin", reported_shas=[local])

        assert set(holdings.tips) == {tip, local}

    def test_a_planted_tracking_ref_adds_nothing(self, clone: tuple[Path, Path, str]) -> None:
        origin, work, tip = clone
        leak = _commit(work, "leak")
        _git(work, "update-ref", "refs/remotes/origin/planted", leak)

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert holdings.tips == (tip,)


def test_where_runs_write_the_checkouts_the_heads_are_listed_and_fetched_in_the_copy_and_reach_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(tmp_path / "workspace"))
    home_under(tmp_path)
    origin = serve_forge_address(tmp_path, monkeypatch)
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "base")
    work = tmp_path / "workspace" / "widget"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "remote", "set-url", "origin", FORGE_URL)
    missing = _commit(origin, "later")
    # the invented forge is reached through the account's url rewrite, which the listing's own check refuses
    monkeypatch.setattr(ForgeGit, "listing_refusal", lambda *_args, **_kwargs: "")
    enter_control_plane(monkeypatch)

    holdings = remote_holdings(work, remote_url=FORGE_URL, remote_name="origin")

    assert holdings.listed, holdings.reason
    assert missing in holdings.tips
    assert _git(work, "cat-file", "-t", missing) == "commit"
    copies = list((tmp_path / "home" / ".local" / "state" / "teatree" / mirror.MIRRORS_DIR).glob("*.git"))
    assert [mirror.Mirror.differences(copy) for copy in copies] == [[]]


class TestARemoteThatCannotBeListedHoldsOnlyWhatGitReported:
    def test_an_unreachable_remote(self, clone: tuple[Path, Path, str], tmp_path: Path) -> None:
        _origin, work, tip = clone
        gone = tmp_path / "no-such-repository"

        holdings = remote_holdings(work, remote_url=str(gone), remote_name="origin", reported_shas=[tip])

        assert not holdings.listed
        assert holdings.tips == (tip,)
        assert "could not list" in holdings.reason

    def test_nothing_is_held_when_nothing_was_reported(self, clone: tuple[Path, Path, str], tmp_path: Path) -> None:
        _origin, work, _tip = clone

        holdings = remote_holdings(work, remote_url=str(tmp_path / "no-such-repository"), remote_name="origin")

        assert not holdings.listed
        assert holdings.tips == ()


class TestAUrlRewriteCannotSendTheListingElsewhere:
    """``url.<x>.insteadOf`` at a fake repository plus an identity ``pushInsteadOf`` keeps the push on the real one."""

    def _split(self, origin: Path, work: Path, fake: Path) -> None:
        _git(work, "config", f"url.{fake}.insteadOf", str(origin))
        _git(work, "config", f"url.{origin}.pushInsteadOf", str(origin))

    def test_the_listing_would_go_to_the_fake_repository(self, clone: tuple[Path, Path, str], tmp_path: Path) -> None:
        origin, work, _tip = clone
        leak = _commit(work, "leak")
        fake = tmp_path / "fake"
        _git(tmp_path, "clone", "-q", str(work), str(fake))
        self._split(origin, work, fake)

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert not holdings.listed, "the push goes to the real remote while the listing would go to the fake one"
        assert leak not in holdings.tips
        assert "insteadOf" in holdings.reason

    def test_the_sha_git_reported_still_counts(self, clone: tuple[Path, Path, str], tmp_path: Path) -> None:
        origin, work, tip = clone
        fake = tmp_path / "fake"
        _git(tmp_path, "clone", "-q", str(work), str(fake))
        self._split(origin, work, fake)

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin", reported_shas=[tip])

        assert holdings.tips == (tip,)

    def test_a_push_url_other_than_the_one_git_passed_is_not_listed(
        self, clone: tuple[Path, Path, str], tmp_path: Path
    ) -> None:
        origin, work, _tip = clone
        elsewhere = tmp_path / "elsewhere"
        _git(tmp_path, "clone", "-q", "--bare", str(origin), str(elsewhere))
        _git(work, "remote", "set-url", "--push", "origin", str(elsewhere))

        holdings = remote_holdings(work, remote_url=str(origin), remote_name="origin")

        assert not holdings.listed
        assert "differs" in holdings.reason
        assert "insteadOf" not in holdings.reason

    def test_a_remote_name_git_does_not_know_is_not_blamed_on_a_rewrite(self, clone: tuple[Path, Path, str]) -> None:
        """A push to a raw URL has no remote of that name; the reason says the push URL could not be confirmed."""
        origin, work, _tip = clone

        holdings = remote_holdings(work, remote_url=str(origin), remote_name=str(origin))

        assert not holdings.listed
        assert "could not confirm the URL git pushes to" in holdings.reason
        assert "insteadOf" not in holdings.reason

    def test_an_unrewritten_url_is_listed(self, clone: tuple[Path, Path, str]) -> None:
        origin, work, _tip = clone

        assert remote_holdings(work, remote_url=str(origin), remote_name="origin").listed


class TestTheCommandLine:
    def _run(self, work: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        return subprocess.run(
            [sys.executable, "-m", "teatree.hooks.remote_holds", *args],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_it_prints_one_tip_per_line(self, clone: tuple[Path, Path, str]) -> None:
        origin, work, tip = clone

        result = self._run(work, str(origin), "origin")

        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == [tip]
        assert result.stderr == ""

    def test_it_says_so_on_stderr_when_the_remote_could_not_be_listed(
        self, clone: tuple[Path, Path, str], tmp_path: Path
    ) -> None:
        _origin, work, tip = clone

        result = self._run(work, str(tmp_path / "no-such-repository"), "origin", tip)

        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == [tip]
        assert "could not list" in result.stderr.lower()
        assert "wider" in result.stderr
