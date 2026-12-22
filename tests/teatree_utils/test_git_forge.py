from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.utils.git_containment import keying, mirror
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_containment.control_plane import REFUSED_STATUS
from teatree.utils.git_containment.mirror import Mirror, MirrorRefusalError
from teatree.utils.git_forge import PUSH_REMOTE, REMOTE, ForgeAddress, ForgeGit, repository_of
from tests._checkout_with_local_config import recording_script
from tests._control_plane import enter_control_plane
from tests._declared_repos import declare, entry
from tests._git_repo import make_git_repo, run_git
from tests._repository_copies import FORGE_URL, serve_forge_address
from tests._test_home import home_under


@dataclass(frozen=True)
class Forge:
    root: Path
    bare: Path
    seed: Path
    checkout: Path
    home: Path

    def advance(self, branch: str, name: str) -> str:
        run_git(self.seed, "checkout", "-q", "-B", branch, f"origin/{branch}")
        (self.seed / name).write_text(f"{name}\n", encoding="utf-8")
        run_git(self.seed, "add", name)
        run_git(self.seed, "commit", "-q", "-m", name)
        run_git(self.seed, "push", "-q", "origin", branch)
        return run_git(self.seed, "rev-parse", "HEAD")

    def commit_in_checkout(self, name: str) -> str:
        (self.checkout / name).write_text(f"{name}\n", encoding="utf-8")
        run_git(self.checkout, "add", name)
        run_git(self.checkout, "commit", "-q", "-m", name)
        return run_git(self.checkout, "rev-parse", "HEAD")

    def copies(self) -> list[Path]:
        return sorted((self.home / ".local" / "state" / "teatree" / mirror.MIRRORS_DIR).glob("*.git"))


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    """A forge at the GitHub address of an invented repository, served from a local folder by the account's config."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(tmp_path / "workspace"))
    home_under(tmp_path)
    bare = make_git_repo(serve_forge_address(tmp_path, monkeypatch), bare=True)
    seed = make_git_repo(tmp_path / "seed")
    run_git(seed, "remote", "add", "origin", str(bare))
    run_git(seed, "push", "-q", "origin", "main")
    checkout = tmp_path / "workspace" / "widget"
    run_git(tmp_path, "clone", "-q", str(bare), str(checkout))
    run_git(checkout, "config", "remote.origin.url", FORGE_URL)
    slug = repository_of(FORGE_URL).partition("/")[2]
    declare(monkeypatch, [entry("widget", slug, forge="github")])
    run_git(checkout, "checkout", "-q", "-b", "mine")
    return Forge(tmp_path, bare, seed, checkout, tmp_path / "home")


@pytest.fixture
def contained(monkeypatch: pytest.MonkeyPatch) -> None:
    enter_control_plane(monkeypatch)


def _in_checkout(forge: Forge, ref: str) -> str:
    return run_git(forge.checkout, "rev-parse", "--verify", "--quiet", ref, check=False)


@pytest.mark.usefixtures("contained")
class TestWhereRunsWriteTheCheckouts:
    def test_a_fetch_lands_in_the_copy_and_reaches_the_checkout_only_when_brought_back(self, forge: Forge) -> None:
        moved = forge.advance("main", "upstream")
        git = ForgeGit(str(forge.checkout))

        assert git.run(["fetch", "--no-tags", REMOTE, "main"]).returncode == 0
        assert git.run(["rev-parse", "refs/remotes/origin/main"]).stdout.strip() == moved
        assert _in_checkout(forge, "refs/remotes/origin/main") != moved

        assert git.bring_back("refs/remotes/origin/main").returncode == 0
        assert _in_checkout(forge, "refs/remotes/origin/main") == moved
        assert [Mirror.differences(copy) for copy in forge.copies()] == [[]]

    def test_a_commit_fetched_by_id_reaches_the_checkout_as_objects_alone(self, forge: Forge) -> None:
        moved = forge.advance("main", "upstream")
        git = ForgeGit(str(forge.checkout))
        refs_before = run_git(forge.checkout, "for-each-ref")

        assert git.run(["fetch", REMOTE, moved]).returncode == 0
        assert run_git(forge.checkout, "cat-file", "-t", moved, check=False) == ""
        assert git.bring_back(moved).returncode == 0

        assert run_git(forge.checkout, "cat-file", "-t", moved) == "commit"
        assert run_git(forge.checkout, "for-each-ref") == refs_before

    def test_a_ref_fetched_here_lands_in_the_checkout_from_the_copy(self, forge: Forge) -> None:
        moved = forge.advance("main", "upstream")

        fetched = ForgeGit(str(forge.checkout)).fetch_here("refs/heads/main", "refs/kept/main")

        assert fetched.returncode == 0, fetched.stderr
        assert _in_checkout(forge, "refs/kept/main") == moved
        assert len(forge.copies()) == 1

    def test_history_is_read_across_the_checkouts_commits_and_the_fetched_ones(self, forge: Forge) -> None:
        forge.advance("main", "upstream")
        mine = forge.commit_in_checkout("mine")
        git = ForgeGit(str(forge.checkout))
        git.run(["fetch", REMOTE, "main"])

        assert git.local("HEAD") == mine
        base = git.run(["merge-base", mine, "refs/remotes/origin/main"])

        assert base.stdout.strip() == run_git(forge.checkout, "rev-parse", "HEAD~1")

    def test_a_push_sends_the_checkouts_commit_and_sets_its_upstream_with_nothing_the_checkout_names_started(
        self, forge: Forge
    ) -> None:
        started = forge.root / "started"
        for hook in ("pre-push", "reference-transaction", "post-update"):
            recording_script(forge.checkout / ".git" / "hooks" / hook, started, hook)
        recording_script(forge.root / "monitor", started, "fsmonitor")
        run_git(forge.checkout, "config", "core.fsmonitor", str(forge.root / "monitor"))
        mine = forge.commit_in_checkout("mine")
        started.unlink(missing_ok=True)

        pushed = ForgeGit(str(forge.checkout)).run(
            Hooks.RAN_ELSEWHERE.on(["push", "--set-upstream", REMOTE, "HEAD:refs/heads/mine"])
        )

        assert pushed.returncode == 0, pushed.stderr
        assert run_git(forge.bare, "rev-parse", "refs/heads/mine") == mine
        assert _in_checkout(forge, "refs/remotes/origin/mine") == mine
        assert run_git(forge.checkout, "config", "branch.mine.merge") == "refs/heads/mine"
        assert not started.exists()

    def test_a_push_naming_its_commit_by_id_holds_it_in_the_copy_first_and_sets_its_upstream(
        self, forge: Forge
    ) -> None:
        mine = forge.commit_in_checkout("mine")

        pushed = ForgeGit(str(forge.checkout)).run(
            Hooks.RAN_ELSEWHERE.on(["push", "--set-upstream", REMOTE, f"{mine}:refs/heads/mine"])
        )

        assert pushed.returncode == 0, pushed.stderr
        assert run_git(forge.bare, "rev-parse", "refs/heads/mine") == mine
        assert run_git(forge.checkout, "config", "branch.mine.merge") == "refs/heads/mine"

    def test_a_push_the_checkouts_hooks_would_gate_is_refused_unless_the_caller_says_they_ran(
        self, forge: Forge
    ) -> None:
        recording_script(forge.checkout / ".git" / "hooks" / "pre-push", forge.root / "started", "pre-push")
        forge.commit_in_checkout("mine")

        refused = ForgeGit(str(forge.checkout)).run(["push", REMOTE, "HEAD:refs/heads/mine"])

        assert refused.returncode == REFUSED_STATUS
        assert "Hooks.RAN_ELSEWHERE" in refused.stderr
        assert run_git(forge.bare, "rev-parse", "--verify", "--quiet", "refs/heads/mine", check=False) == ""
        assert forge.copies() == []

    def test_a_leased_push_takes_the_checkouts_tracking_ref_as_its_lease(self, forge: Forge) -> None:
        git = ForgeGit(str(forge.checkout))
        forge.commit_in_checkout("mine")
        git.run(["push", "--set-upstream", REMOTE, "HEAD:refs/heads/mine"])
        run_git(forge.seed, "fetch", "-q", "origin")
        forge.advance("mine", "elsewhere")
        forge.commit_in_checkout("again")

        refused = git.run(["push", "--force-with-lease", REMOTE, "HEAD:refs/heads/mine"])

        assert refused.returncode != 0
        assert "stale info" in refused.stderr

    def test_a_remote_address_off_the_forges_answers_the_refusal_and_makes_no_copy(self, forge: Forge) -> None:
        run_git(forge.checkout, "config", "remote.origin.url", "https://elsewhere.example/acme/widget.git")
        git = ForgeGit(str(forge.checkout))

        refused = git.run(["fetch", REMOTE, "main"])

        assert refused.returncode == REFUSED_STATUS
        assert "elsewhere.example" in refused.stderr
        assert git.local("HEAD") == ""
        assert forge.copies() == []

    @pytest.mark.parametrize(
        "url",
        [
            "https://user:hidden-part@github.com/acme/widget.git",
            "https://ghp_hiddenpart123@elsewhere.example/acme/widget.git",
            "https://github.com/acme/widget.git?hidden-part=1",
            "https://github.com/acme/widget.git#hidden-part",
        ],
        ids=["user-and-password", "token-as-user", "query", "fragment"],
    )
    def test_a_refusal_names_the_address_without_its_user_part_query_or_fragment(
        self, forge: Forge, url: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        run_git(forge.checkout, "config", "remote.origin.url", url)

        with caplog.at_level("DEBUG", logger="teatree.utils.git_forge"):
            refused = ForgeGit(str(forge.checkout)).run(["fetch", REMOTE, "main"])
        with pytest.raises(MirrorRefusalError) as raised:
            ForgeAddress.from_url(url)

        assert refused.returncode == REFUSED_STATUS
        for shown in (refused.stderr, caplog.text, str(raised.value)):
            assert "hidden" not in shown
            assert "acme/widget" in shown

    @pytest.mark.parametrize("words", [["fetch", "--all"], ["fetch", "--depth=1", REMOTE, "main"]])
    def test_what_a_copy_cannot_hold_is_refused(self, forge: Forge, words: list[str]) -> None:
        assert ForgeGit(str(forge.checkout)).run(words).returncode == REFUSED_STATUS


def test_uncontained_every_git_runs_in_the_checkout_and_no_copy_is_made(forge: Forge) -> None:
    moved = forge.advance("main", "upstream")
    git = ForgeGit(str(forge.checkout))

    assert git.run(["fetch", REMOTE, "main"]).returncode == 0
    assert git.bring_back("refs/remotes/origin/main").returncode == 0

    assert _in_checkout(forge, "refs/remotes/origin/main") == moved
    assert forge.copies() == []


def test_uncontained_a_ref_fetched_here_is_fetched_by_the_checkout_itself(forge: Forge) -> None:
    moved = forge.advance("main", "upstream")

    assert ForgeGit(str(forge.checkout)).fetch_here("refs/heads/main", "refs/kept/main").returncode == 0

    assert _in_checkout(forge, "refs/kept/main") == moved
    assert forge.copies() == []


def test_uncontained_where_a_push_goes_is_the_push_address_git_itself_would_use(forge: Forge) -> None:
    make_git_repo(forge.bare.with_name("other.git"), bare=True)
    run_git(forge.checkout, "config", "remote.origin.pushurl", str(forge.bare.with_name("other.git")))

    assert "refs/heads/main" not in ForgeGit(str(forge.checkout)).run(["ls-remote", PUSH_REMOTE]).stdout


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/acme/widget.git", "github.com/acme/widget"),
        ("https://gitlab.com/group/sub/project", "gitlab.com/group/sub/project"),
    ],
)
def test_an_https_address_of_a_forge_repository_names_its_copy(url: str, name: str) -> None:
    assert ForgeAddress.from_url(url).name == name


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:acme/widget.git",
        "ssh://git@github.com/acme/widget.git",
        "http://github.com/acme/widget.git",
        "https://elsewhere.example/acme/widget.git",
        "https://user:secret@github.com/acme/widget.git",
        "https://github.com:8443/acme/widget.git",
        "https://github.com/acme/../widget.git",
        "https://github.com/widget",
        "https://github.com/acme/widget?x=1",
        "",
    ],
)
def test_any_other_address_is_refused(url: str) -> None:
    with pytest.raises(MirrorRefusalError):
        ForgeAddress.from_url(url)


@dataclass(frozen=True)
class TwoRemotes:
    """A clone of *real*, and *other*: a second repository whose default branch holds a commit *real* never had."""

    clone: Path
    real: Path
    other: Path
    unseen: str


@pytest.fixture
def two_remotes(tmp_path: Path) -> TwoRemotes:
    real = make_git_repo(tmp_path / "real.git", bare=True, initial_commit=False)
    seed = make_git_repo(tmp_path / "seed")
    run_git(seed, "push", "-q", str(real), "main")
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(real), str(clone))
    run_git(seed, "commit", "-q", "--allow-empty", "-m", "only the other repository has it")
    other = make_git_repo(tmp_path / "other.git", bare=True, initial_commit=False)
    run_git(seed, "push", "-q", str(other), "main")
    return TwoRemotes(clone, real, other, run_git(seed, "rev-parse", "HEAD"))


def test_the_default_tip_is_read_where_the_push_goes_whatever_spelling_names_it(two_remotes: TwoRemotes) -> None:
    run_git(two_remotes.clone, "remote", "set-url", "--push", "origin", f"file://{two_remotes.real}")

    with patch.object(ForgeGit, "run", autospec=True, side_effect=ForgeGit.run) as sent:
        tip = ForgeGit(str(two_remotes.clone)).default_tip()

    assert tip.usable == run_git(two_remotes.real, "rev-parse", "main")
    assert sent.call_args.args[1] == ["ls-remote", PUSH_REMOTE, "HEAD"]


def test_a_named_branch_tip_is_read_where_the_push_goes(two_remotes: TwoRemotes) -> None:
    run_git(two_remotes.real, "branch", "release", "main")
    run_git(two_remotes.clone, "remote", "set-url", "--push", "origin", f"file://{two_remotes.real}")

    with patch.object(ForgeGit, "run", autospec=True, side_effect=ForgeGit.run) as sent:
        tip = ForgeGit(str(two_remotes.clone)).branch_tip("release")

    assert tip.usable == run_git(two_remotes.real, "rev-parse", "release")
    assert sent.call_args.args[1] == ["ls-remote", PUSH_REMOTE, "refs/heads/release"]


def test_a_fetch_address_naming_another_repository_gives_no_tip(two_remotes: TwoRemotes) -> None:
    run_git(two_remotes.clone, "remote", "set-url", "origin", str(two_remotes.other))
    run_git(two_remotes.clone, "remote", "set-url", "--push", "origin", str(two_remotes.real))
    forge = ForgeGit(str(two_remotes.clone))

    assert "name different repositories" in forge.split_addresses()
    assert not forge.default_tip().usable
    assert not forge.branch_tip("main").usable
    assert forge.reads()("ls-remote", "origin", "HEAD") == (REFUSED_STATUS, "")
    assert not run_git(two_remotes.clone, "cat-file", "-t", two_remotes.unseen, check=False)


def test_insteadof_rules_that_send_the_fetch_elsewhere_give_no_tip(two_remotes: TwoRemotes) -> None:
    named = "https://example.test/acme/widget.git"
    run_git(two_remotes.clone, "remote", "set-url", "origin", named)
    run_git(two_remotes.clone, "config", f"url.{two_remotes.other}.insteadOf", named)
    run_git(two_remotes.clone, "config", f"url.{two_remotes.real}.pushInsteadOf", named)
    forge = ForgeGit(str(two_remotes.clone))

    assert "as git resolves them" in forge.split_addresses()
    assert not forge.default_tip().usable


def _listing_sent_to_a_repository_spelled_the_same(two_remotes: TwoRemotes) -> ForgeGit:
    pushed_to = f"file://{two_remotes.real}"
    planted = str(two_remotes.real).lstrip("/")
    run_git(two_remotes.clone.parent, "clone", "-q", "--bare", str(two_remotes.other), str(two_remotes.clone / planted))
    run_git(two_remotes.clone, "remote", "set-url", "origin", pushed_to)
    run_git(two_remotes.clone, "config", f"url.{planted}.insteadOf", pushed_to)
    run_git(two_remotes.clone, "config", f"url.{pushed_to}.pushInsteadOf", pushed_to)
    return ForgeGit(str(two_remotes.clone))


def test_a_push_address_insteadof_rewrites_to_a_repository_spelled_the_same_gives_no_tip(
    two_remotes: TwoRemotes,
) -> None:
    forge = _listing_sent_to_a_repository_spelled_the_same(two_remotes)

    assert not forge.split_addresses()
    assert not forge.default_tip().usable
    assert forge.reads()("ls-remote", "origin", "HEAD") == (REFUSED_STATUS, "")
    assert not run_git(two_remotes.clone, "cat-file", "-t", two_remotes.unseen, check=False)


def test_a_direct_read_at_the_push_remote_git_would_send_elsewhere_is_refused(two_remotes: TwoRemotes) -> None:
    done = _listing_sent_to_a_repository_spelled_the_same(two_remotes).run(["ls-remote", PUSH_REMOTE, "HEAD"])

    assert done.returncode == REFUSED_STATUS
    assert two_remotes.unseen not in done.stdout


def test_an_insteadof_rewrite_the_push_also_takes_still_gives_the_tip(two_remotes: TwoRemotes) -> None:
    named = "https://example.test/acme/widget.git"
    run_git(two_remotes.clone, "remote", "set-url", "origin", named)
    run_git(two_remotes.clone, "config", f"url.{two_remotes.real}.insteadOf", named)

    assert ForgeGit(str(two_remotes.clone)).default_tip().usable == run_git(two_remotes.real, "rev-parse", "main")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://gitlab.com/acme/widget.git", "git@gitlab.com:acme/widget.git"),
        ("https://GitLab.com/acme/widget/", "ssh://git@gitlab.com/acme/widget.git"),
        ("/srv/remote.git", "file:///srv/remote.git/"),
    ],
)
def test_one_repository_spelled_two_ways_is_one_repository(first: str, second: str) -> None:
    assert repository_of(first) == repository_of(second)


def test_two_repositories_stay_two() -> None:
    assert repository_of("https://gitlab.com/acme/widget.git") != repository_of("https://gitlab.com/acme/other.git")


def test_a_tip_the_push_address_moved_to_is_fetched_into_the_checkout_by_its_id(two_remotes: TwoRemotes) -> None:
    run_git(two_remotes.clone.parent / "seed", "push", "-q", str(two_remotes.real), "main")

    tip = ForgeGit(str(two_remotes.clone)).default_tip()

    assert tip.usable == two_remotes.unseen
    assert run_git(two_remotes.clone, "cat-file", "-t", two_remotes.unseen) == "commit"


def test_a_checkout_without_the_remote_reads_nothing(tmp_path: Path) -> None:
    forge = ForgeGit(str(make_git_repo(tmp_path / "alone")))

    assert "has no address" in forge.split_addresses()
    assert not forge.default_tip().usable


def test_an_address_no_url_parser_reads_is_compared_as_written() -> None:
    assert repository_of("https://[acme/widget.git") != repository_of("https://gitlab.com/acme/widget.git")
