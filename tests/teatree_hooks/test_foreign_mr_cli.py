"""The host-routed foreign-open-MR resolver behind the pre-push guard.

The guard resolved the backing MR with ``gh`` alone and gave up when ``gh`` was
absent, so on a GitLab remote it could never fire: the one forge it knew how to
ask was the one the branch does not live on, and a guard that cannot fire is
indistinguishable from one that found nothing.

Integration in the spirit of the Test-Writing Doctrine: real forge CLIs are
faked as executables on ``PATH`` (the unstoppable network), everything else runs
for real. Each shim answers in its tool's OWN idiom — ``gh`` honours ``--jq``,
``glab api`` has no such flag and returns JSON.
"""

import json
import os
import stat
from pathlib import Path

import pytest

from teatree.hooks.foreign_mr_cli import (
    ALIAS_UNRESOLVED_VERDICT,
    DERIVED_IDENTITIES_KEY,
    NONE_VERDICT,
    PROBE_NO_LOGIN,
    REMOTE_EMPTY_VERDICT,
    UNKNOWN_VERDICT,
    foreign_mr_verdict,
)
from tests._control_store import ControlStore

_GITLAB_REMOTE = "https://gitlab.com/acme-eng/widget.git"
_GITHUB_REMOTE = "https://github.com/acme/widget.git"


def _write_shim(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / name
    shim.write_text(f"#!/usr/bin/env python3\nimport json, sys\nargs = sys.argv[1:]\n{body}\nsys.exit(1)\n", "utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _glab_shim(bin_dir: Path, *, username: str, merge_requests: list[dict[str, object]]) -> None:
    _write_shim(
        bin_dir,
        "glab",
        "if args[:2] == ['api', 'user']:\n"
        f"    print(json.dumps({{'username': {username!r}}}))\n"
        "    sys.exit(0)\n"
        "if args[0] == 'api' and 'merge_requests' in args[1]:\n"
        f"    rows = json.loads({json.dumps(merge_requests)!r})\n"
        "    from urllib.parse import unquote\n"
        "    branch = unquote(args[1].split('source_branch=')[1].split('&')[0])\n"
        "    print(json.dumps([r for r in rows if r['source_branch'] == branch]))\n"
        "    sys.exit(0)\n",
    )


def _gh_shim(bin_dir: Path, *, login: str, prs: list[dict[str, object]]) -> None:
    _write_shim(
        bin_dir,
        "gh",
        "if args[:2] == ['api', 'user']:\n"
        f"    print({login!r})\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['pr', 'list']:\n"
        f"    rows = json.loads({json.dumps(prs)!r})\n"
        "    head = args[args.index('--head') + 1]\n"
        "    print(json.dumps([pr for pr in rows if pr['headRefName'] == head]))\n"
        "    sys.exit(0)\n",
    )


@pytest.fixture
def forge_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty dir prepended to PATH, so only the shims a test writes resolve."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


def _mr(branch: str, author: str, iid: int = 77) -> dict[str, object]:
    return {"iid": iid, "source_branch": branch, "author": {"username": author}}


class TestGitLabRemotesAreResolved:
    def test_a_foreign_open_mr_on_a_gitlab_remote_is_reported(self, forge_bin: Path) -> None:
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "teammate")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 77 teammate me"

    def test_our_own_open_mr_is_reported_as_ours(self, forge_bin: Path) -> None:
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "Me")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "OWN 77"

    def test_who_we_are_is_asked_of_the_remote_s_own_host(self, forge_bin: Path) -> None:
        _write_shim(
            forge_bin,
            "glab",
            "if args == ['api', 'user', '--hostname', 'gitlab.com']:\n"
            "    print(json.dumps({'username': 'teammate'}))\n"
            "    sys.exit(0)\n"
            "if args[0] == 'api' and 'merge_requests' in args[1]:\n"
            f"    print(json.dumps([{json.dumps(_mr('feature-x', 'teammate'))}]))\n"
            "    sys.exit(0)\n",
        )
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "OWN 77"

    @pytest.mark.parametrize("order", ["ours-first", "teammate-first"])
    def test_a_teammate_mr_on_the_branch_is_foreign_whatever_the_listing_order(
        self, forge_bin: Path, order: str
    ) -> None:
        ours, theirs = _mr("feature-x", "me"), _mr("feature-x", "teammate", iid=78)
        _glab_shim(
            forge_bin, username="me", merge_requests=[theirs, ours] if order == "teammate-first" else [ours, theirs]
        )
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 78 teammate me"

    def test_a_teammate_mr_from_a_fork_does_not_decide_whose_branch_this_is(self, forge_bin: Path) -> None:
        fork = {**_mr("feature-x", "teammate", iid=78), "source_project_id": 2, "target_project_id": 1}
        _glab_shim(forge_bin, username="me", merge_requests=[fork, _mr("feature-x", "me")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "OWN 77"

    def test_the_open_mrs_are_listed_on_the_remote_s_own_host(self, forge_bin: Path) -> None:
        _write_shim(
            forge_bin,
            "glab",
            "if args[:2] == ['api', 'user']:\n"
            "    print(json.dumps({'username': 'me'}))\n"
            "    sys.exit(0)\n"
            "if args[0] == 'api' and 'merge_requests' in args[1] and args[2:] == ['--hostname', 'gitlab.com']:\n"
            f"    print(json.dumps([{json.dumps(_mr('feature-x', 'teammate'))}]))\n"
            "    sys.exit(0)\n",
        )
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 77 teammate me"

    def test_a_branch_with_no_open_mr_is_none(self, forge_bin: Path) -> None:
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("other-branch", "teammate")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == NONE_VERDICT

    def test_a_gitlab_remote_is_never_routed_to_gh(self, forge_bin: Path) -> None:
        # Only `gh` is installed. Routing a GitLab remote to it is exactly the
        # defect: it would answer about a repo on the wrong forge, or not at all.
        _gh_shim(forge_bin, login="me", prs=[{"number": 5, "headRefName": "feature-x", "author": {"login": "them"}}])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == NONE_VERDICT


class TestGitHubRemotesKeepWorking:
    def test_unresolved_identity_reaches_the_guard_scrubbed(
        self, forge_bin: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = "gh" + "p_" + "s" * 36
        monkeypatch.setenv("GH_TOKEN", sentinel)
        _write_shim(
            forge_bin,
            "gh",
            "if args[:2] == ['pr', 'list']:\n"
            "    print(json.dumps([{'number': 42, 'headRefName': 'feature-x', 'author': {'login': 'them'}}]))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['api', 'user']:\n"
            f"    print('x' * 390 + {sentinel!r}, file=sys.stderr)\n"
            "    sys.exit(4)\n",
        )

        verdict = foreign_mr_verdict(_GITHUB_REMOTE, "feature-x")

        assert verdict.startswith("UNKNOWN 42 them gh exit 4:")
        assert sentinel not in verdict
        assert sentinel[:15] not in verdict
        assert "<redacted>" in verdict

    def test_a_foreign_open_pr_on_a_github_remote_is_reported(self, forge_bin: Path) -> None:
        _gh_shim(forge_bin, login="me", prs=[{"number": 42, "headRefName": "feature-x", "author": {"login": "them"}}])
        assert foreign_mr_verdict(_GITHUB_REMOTE, "feature-x") == "FOREIGN 42 them me"

    @pytest.mark.parametrize("order", ["authorless-first", "teammate-first"])
    def test_a_readable_teammate_pr_beside_an_authorless_one_is_foreign(self, forge_bin: Path, order: str) -> None:
        authorless = {"number": 5, "headRefName": "feature-x", "author": {"login": ""}}
        teammate = {"number": 42, "headRefName": "feature-x", "author": {"login": "them"}}
        prs = [authorless, teammate] if order == "authorless-first" else [teammate, authorless]
        _gh_shim(forge_bin, login="me", prs=prs)
        assert foreign_mr_verdict(_GITHUB_REMOTE, "feature-x") == "FOREIGN 42 them me"

    def test_the_open_prs_are_listed_on_the_remote_s_own_host(self, forge_bin: Path) -> None:
        _write_shim(
            forge_bin,
            "gh",
            "if args[:2] == ['api', 'user']:\n"
            "    print('me')\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'list'] and args[args.index('--repo') + 1] == 'github.com/acme/widget':\n"
            "    print(json.dumps([{'number': 42, 'author': {'login': 'them'}}]))\n"
            "    sys.exit(0)\n",
        )
        assert foreign_mr_verdict(_GITHUB_REMOTE, "feature-x") == "FOREIGN 42 them me"


class TestEveryUnresolvableStepFailsOpen:
    @pytest.mark.parametrize(
        ("remote", "branch"),
        [
            ("https://example.invalid/acme/widget.git", "feature-x"),  # host routes nowhere
            (_GITLAB_REMOTE, ""),  # no branch to ask about
        ],
    )
    def test_an_unaskable_question_is_none(self, remote: str, branch: str, forge_bin: Path) -> None:
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "teammate")])
        assert foreign_mr_verdict(remote, branch) == NONE_VERDICT

    def test_unresolvable_ssh_alias_refuses_with_hostname_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ssh_dir = tmp_path / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "config").write_text("", encoding="utf-8")
        monkeypatch.setattr("teatree.hooks._ssh_alias.Path.home", lambda: tmp_path)
        verdict = foreign_mr_verdict("git@missing-alias:acme/widget.git", "feature-x")
        assert verdict == f"{ALIAS_UNRESOLVED_VERDICT} missing-alias"

    def test_empty_remote_has_its_own_verdict(self) -> None:
        # No MR was looked up, so the verdict carries no MR number and no author to render.
        assert foreign_mr_verdict("", "feature-x") == REMOTE_EMPTY_VERDICT
        assert foreign_mr_verdict("  ", "feature-x") == REMOTE_EMPTY_VERDICT

    def test_no_forge_cli_on_path_is_none(self, forge_bin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PATH", str(forge_bin))
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == NONE_VERDICT


def _mr_but_no_identity(forge_bin: Path, author: str = "teammate") -> None:
    """A ``glab`` that resolves the open MR but 401s on ``api user`` (the container venue)."""
    _write_shim(
        forge_bin,
        "glab",
        "if args[0] == 'api' and 'merge_requests' in args[1]:\n"
        f"    print(json.dumps([{json.dumps(_mr('feature-x', author))}]))\n"
        "    sys.exit(0)\n",
    )


class TestAnUnresolvableIdentityFailsClosed:
    """An open MR whose OWN-vs-FOREIGN question no identity can settle is UNKNOWN.

    Answering NONE made the guard's protection venue-dependent: the same push was
    refused on the host and permitted in the container, and the container route
    minted none of the audit token the documented escape exists to create.
    """

    def test_an_unresolvable_login_is_unknown(self, forge_bin: Path) -> None:
        _mr_but_no_identity(forge_bin)
        assert (
            foreign_mr_verdict(_GITLAB_REMOTE, "feature-x")
            == f"{UNKNOWN_VERDICT} 77 teammate glab exit 1 with no stderr"
        )

    def test_the_unknown_verdict_is_not_none(self, forge_bin: Path) -> None:
        _mr_but_no_identity(forge_bin)
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") != NONE_VERDICT

    def test_the_unknown_verdict_names_the_probe_that_did_not_answer(self, forge_bin: Path) -> None:
        _mr_but_no_identity(forge_bin)
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x").split()[3] == "glab"

    def test_the_unknown_verdict_names_the_author_it_could_not_attribute(self, forge_bin: Path) -> None:
        """Field 3 is the MR author on BOTH blocking verdicts — withholding it hides whose MR is at stake."""
        _mr_but_no_identity(forge_bin)
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x").split()[2] == "teammate"

    def test_the_unknown_verdict_names_the_cause_the_probe_actually_produced(self, forge_bin: Path) -> None:
        """A 401 and a timeout are different observations; the refusal must not assert one for the other."""
        _mr_but_no_identity(forge_bin)
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x").split(maxsplit=4)[4] == "exit 1 with no stderr"

    def test_a_probe_that_answers_without_a_login_is_named_as_such(self, forge_bin: Path) -> None:
        _write_shim(
            forge_bin,
            "glab",
            "if args[:2] == ['api', 'user']:\n"
            "    print(json.dumps({'name': 'no username key here'}))\n"
            "    sys.exit(0)\n"
            "if args[0] == 'api' and 'merge_requests' in args[1]:\n"
            f"    print(json.dumps([{json.dumps(_mr('feature-x', 'teammate'))}]))\n"
            "    sys.exit(0)\n",
        )
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x").split(maxsplit=4)[4] == PROBE_NO_LOGIN


def _seed_self_identities(store: ControlStore, identities: dict[str, object]) -> None:
    store.set_setting(DERIVED_IDENTITIES_KEY, identities)


class TestOurOwnBotIsNotATeammate:
    """A factory bot authors our MRs.

    The guard asks ONE forge CLI who we are, so a bot-authored MR of our own
    reads exactly like a teammate's and every push to it is refused. The
    operator declares the identities it also acts as, per host; nothing else
    becomes ours.
    """

    def test_an_mr_authored_by_a_declared_self_identity_is_ours(
        self, forge_bin: Path, control_store: ControlStore
    ) -> None:
        _seed_self_identities(control_store, {"gitlab.com": ["acme-factory-bot"]})
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "acme-factory-bot")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "OWN 77"

    def test_a_teammate_is_still_foreign_while_a_self_identity_is_declared(
        self, forge_bin: Path, control_store: ControlStore
    ) -> None:
        # The load-bearing half: declaring our bot must not make everyone ours.
        _seed_self_identities(control_store, {"gitlab.com": ["acme-factory-bot"]})
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "teammate")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 77 teammate me"

    def test_an_identity_declared_for_another_host_does_not_apply(
        self, forge_bin: Path, control_store: ControlStore
    ) -> None:
        _seed_self_identities(control_store, {"github.com": ["acme-factory-bot"]})
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "acme-factory-bot")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 77 acme-factory-bot me"

    def test_declaring_nothing_leaves_the_verdict_unchanged(self, forge_bin: Path, control_store: ControlStore) -> None:
        _glab_shim(forge_bin, username="me", merge_requests=[_mr("feature-x", "acme-factory-bot")])
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "FOREIGN 77 acme-factory-bot me"

    def test_a_declared_identity_answers_without_the_probe(self, forge_bin: Path, control_store: ControlStore) -> None:
        """The declaration is a cold config read, so a venue whose probe 401s still pushes to its own MRs."""
        _seed_self_identities(control_store, {"gitlab.com": ["acme-factory-bot"]})
        _mr_but_no_identity(forge_bin, author="acme-factory-bot")
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x") == "OWN 77"

    def test_an_undeclared_author_is_still_unknown_when_the_probe_cannot_answer(
        self, forge_bin: Path, control_store: ControlStore
    ) -> None:
        # The load-bearing half: consulting the declaration first must not blanket-allow.
        _seed_self_identities(control_store, {"gitlab.com": ["acme-factory-bot"]})
        _mr_but_no_identity(forge_bin, author="teammate")
        assert foreign_mr_verdict(_GITLAB_REMOTE, "feature-x").split()[0] == UNKNOWN_VERDICT


class TestRenovatesOwnBranchTakesTheFactoryFix:
    BRANCH = "renovate/websocket-driver"

    @staticmethod
    def _renovate_mr(author: str, *, bot: object = None, branch: str = BRANCH, iid: int = 77) -> dict[str, object]:
        node: dict[str, object] = {"username": author} | ({} if bot is None else {"bot": bot})
        return {"iid": iid, "source_branch": branch, "author": node}

    @pytest.mark.parametrize(
        ("listed", "author", "bot"),
        [("group_1_bot_abc", "group_1_bot_abc", None), ("renovate-bot", "Renovate-Bot", True)],
        ids=["a group token bot", "an account the forge declares a bot"],
    )
    def test_an_exactly_listed_bot_on_its_own_branch_is_not_foreign(
        self, forge_bin: Path, control_store: ControlStore, listed: str, author: str, bot: object
    ) -> None:
        control_store.set_setting("renovate_author_logins", [listed])
        _glab_shim(forge_bin, username="me", merge_requests=[self._renovate_mr(author, bot=bot)])
        assert foreign_mr_verdict(_GITLAB_REMOTE, self.BRANCH) == "OWN 77"

    @pytest.mark.parametrize(
        "case",
        [
            ("group_1_bot_abc", "group_1_bot_abcd", None, BRANCH),
            ("renovate-bot", "renovate-bot", False, BRANCH),
            ("renovate-bot", "renovate-bot", None, BRANCH),
            ("renovate-bot", "renovate-bot", "yes", BRANCH),
            ("group_1_bot_abc", "group_1_bot_abc", None, "deps-x"),
            ("", "group_1_bot_abc", None, BRANCH),
        ],
        ids=[
            "a look-alike login",
            "the listed login but not a bot",
            "no account type to read",
            "an account type that is not a boolean",
            "off the renovate branch namespace",
            "no login listed",
        ],
    )
    def test_anything_short_of_a_listed_bot_on_its_branch_stays_foreign(
        self, forge_bin: Path, control_store: ControlStore, case: tuple[str, str, object, str]
    ) -> None:
        listed, author, bot, branch = case
        control_store.set_setting("renovate_author_logins", [listed] if listed else [])
        _glab_shim(forge_bin, username="me", merge_requests=[self._renovate_mr(author, bot=bot, branch=branch)])
        assert foreign_mr_verdict(_GITLAB_REMOTE, branch) == f"FOREIGN 77 {author} me"
