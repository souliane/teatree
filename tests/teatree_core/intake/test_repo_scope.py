"""Forge-host-keyed repo-SCOPE classifier.

SCOPE = owned vs unknown, the axis orthogonal to VISIBILITY (public/private
leak-prevention, fails OPEN) and COLLABORATION (the author/review gate). The
headline guard is host-awareness: a ``gitlab.com/souliane/x`` target must NOT
match a ``{"github.com": ["souliane"]}`` scope — the EXACT host-key lookup is
the structural fix.
"""

from pathlib import Path

import pytest

from teatree.core.intake.repo_scope import RepoIdentity, host_aware_owns, identity_from_host_and_slug, normalize_host

_TEATREE_SCOPE = {"github.com": ["souliane", "acme-eng/widget-overlay"]}


def _repo_scope(host: str, slug: str, owned: dict[str, list[str]]) -> str:
    """Project the live host-aware ownership verdict into the test's labels."""
    return "owned" if host_aware_owns(owned, identity_from_host_and_slug(host, slug)) else "unknown"


class TestNormalizeHost:
    def test_lowercases_and_strips_scheme_user_port_www_git(self) -> None:
        assert normalize_host("https://www.GitHub.com:443/owner/repo.git") == "github.com"

    def test_ssh_scp_form(self) -> None:
        assert normalize_host("git@gitlab.com") == "gitlab.com"

    def test_bare_host_is_unchanged(self) -> None:
        assert normalize_host("gitlab.acme.internal") == "gitlab.acme.internal"


class TestRepoScopeOwnedUnknown:
    def test_owned_github_repo_is_owned(self) -> None:
        assert _repo_scope("github.com", "souliane/teatree", _TEATREE_SCOPE) == "owned"

    def test_owned_exact_namespace_entry(self) -> None:
        assert _repo_scope("github.com", "acme-eng/widget-overlay", _TEATREE_SCOPE) == "owned"

    def test_unknown_github_repo(self) -> None:
        assert _repo_scope("github.com", "randomuser/randomrepo", _TEATREE_SCOPE) == "unknown"

    def test_dotless_alias_is_unknown_fail_safe(self) -> None:
        assert _repo_scope("gh-personal", "souliane/teatree", _TEATREE_SCOPE) == "unknown"


class TestHostGateIsSymmetric:
    """Host-symmetric matching would let a gitlab repo match a github scope."""

    def test_gitlab_repo_does_not_match_github_scope(self) -> None:
        assert _repo_scope("gitlab.com", "souliane/x", {"github.com": ["souliane"]}) == "unknown"

    def test_github_repo_matches_github_scope(self) -> None:
        assert _repo_scope("github.com", "souliane/teatree", {"github.com": ["souliane"]}) == "owned"

    def test_same_namespace_different_host_is_unknown(self) -> None:
        gh = RepoIdentity(host="github.com", namespace="souliane/x")
        gl = RepoIdentity(host="gitlab.com", namespace="souliane/x")
        scope = {"github.com": ["souliane"]}
        assert host_aware_owns(scope, gh) is True
        assert host_aware_owns(scope, gl) is False


class TestWholeHostWildcard:
    def test_star_owns_every_namespace_on_that_host(self) -> None:
        scope = {"gitlab.acme.internal": ["*"]}
        assert host_aware_owns(scope, RepoIdentity(host="gitlab.acme.internal", namespace="team/svc")) is True

    def test_star_does_not_leak_to_other_hosts(self) -> None:
        scope = {"gitlab.acme.internal": ["*"]}
        assert host_aware_owns(scope, RepoIdentity(host="github.com", namespace="team/svc")) is False


class TestPolarityFailsClosed:
    """Ownership fails CLOSED: an unresolvable / empty identity is ``unknown``.

    This is the OPPOSITE polarity to the VISIBILITY gate, which fails OPEN
    (an unknown repo there is treated as not-private / scanned-as-public).
    The two verdicts are never shared — see ``host_aware_owns`` and
    ``teatree.hooks.publish_destination`` docstrings.
    """

    def test_empty_identity_is_unknown(self) -> None:
        assert host_aware_owns(_TEATREE_SCOPE, RepoIdentity(host="", namespace="")) is False

    def test_host_present_but_no_namespace_is_unknown(self) -> None:
        assert host_aware_owns(_TEATREE_SCOPE, RepoIdentity(host="github.com", namespace="")) is False

    def test_substring_owner_does_not_falsely_match(self) -> None:
        fork = RepoIdentity(host="github.com", namespace="souliane-fork/x")
        assert host_aware_owns({"github.com": ["souliane"]}, fork) is False


class TestAnUnresolvableHostYieldsNoIdentity:
    """A dotless or alias host is the uncertainty axis (empty identity), never a known-but-unowned host."""

    def test_dotless_host_yields_empty_identity(self) -> None:
        assert identity_from_host_and_slug("gh-personal", "souliane/teatree") == RepoIdentity(host="", namespace="")

    def test_dotted_host_yields_a_resolved_identity(self) -> None:
        identity = identity_from_host_and_slug("https://gitlab.com/x/-/issues/1", "x/overlay-repo")
        assert identity == RepoIdentity(host="gitlab.com", namespace="x/overlay-repo")


class TestTheOriginIsReadInOneParse:
    @pytest.mark.parametrize(
        ("remote", "identity"),
        [
            ("git@github.com:owner/repo.git", RepoIdentity("github.com", "owner/repo")),
            ("https://github.com/owner/repo.git", RepoIdentity("github.com", "owner/repo")),
            ("ssh://git@ssh.github.com:443/owner/repo.git", RepoIdentity("ssh.github.com", "owner/repo")),
            ("https://github.com@evil.example/owner/repo.git", RepoIdentity("evil.example", "owner/repo")),
        ],
    )
    def test_the_host_and_the_repository_come_from_the_same_address(self, remote: str, identity: RepoIdentity) -> None:
        assert RepoIdentity.from_remote(remote) == identity

    @pytest.mark.parametrize(
        "remote",
        [
            "https://evil.example#@github.com/owner/repo",
            "https://github.com/owner/repo?ref=main",
            "https://user@github.com@evil.example/owner/repo.git",
            "git@github.com@evil.example:owner/repo.git",
        ],
    )
    def test_an_address_two_readings_could_split_names_no_repository(self, remote: str) -> None:
        assert RepoIdentity.from_remote(remote) == RepoIdentity(host="", namespace="")

    @pytest.mark.parametrize(
        "remote",
        [
            "../x.git",
            "foo.bar/x.git",
            "/srv/repo.git",
            "file:///abs/repo.git",
            "file://files.example/owner/repo.git",
            "foo://forge.example/owner/repo.git",
        ],
    )
    def test_a_relative_or_local_path_origin_has_no_host(self, remote: str) -> None:
        assert RepoIdentity.from_remote(remote) == RepoIdentity(host="", namespace="")

    def test_an_ssh_host_alias_reads_as_its_forge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".ssh").mkdir()
        (tmp_path / ".ssh" / "config").write_text("Host forge-alias\n  HostName github.com\n", encoding="utf-8")
        monkeypatch.setattr("teatree.hooks._ssh_alias.Path.home", lambda: tmp_path)

        assert RepoIdentity.from_remote("git@forge-alias:owner/repo.git") == RepoIdentity("github.com", "owner/repo")
