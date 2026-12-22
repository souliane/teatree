"""The forge answer is the only visibility source: each consumer reads it per host, an unproven target is public."""

import shlex
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.core.gates.privacy_gate import target_is_public
from teatree.core.review.head_provenance import repo_is_internal
from teatree.hooks import (
    _private_repo_entries,
    _repo_visibility,
    _ssh_alias,
    public_visibility,
    publish_destination,
    publish_surface,
)
from teatree.hooks.leak_policy import Visibility
from teatree.hooks.repo_visibility_cli import visibility_for_remote
from teatree.utils.run import TimeoutExpired


def _answer_probe(monkeypatch: pytest.MonkeyPatch, answer: str | None) -> None:
    monkeypatch.setattr(_repo_visibility, "slug_visibility", lambda _slug: answer)
    monkeypatch.setattr("teatree.hooks.repo_visibility_cli.slug_visibility", lambda _slug: answer)


@pytest.mark.parametrize("probe", ["PUBLIC", "PRIVATE", None])
def test_probe_answer_is_shared_across_gitlab_consumers(monkeypatch: pytest.MonkeyPatch, probe: str | None) -> None:
    _answer_probe(monkeypatch, probe)
    slug = "gitlab.com/acme-eng/widget"
    private = probe == "PRIVATE"
    dest = publish_destination.Destination(slug="acme-eng/widget", via="flag", forge="gitlab")

    assert _private_repo_entries.private_repo_visibility(slug, ops=_repo_visibility) == probe
    assert publish_surface.segment_target_is_private(
        ["glab", "issue", "create", "--repo", "acme-eng/widget"], None
    ) is (private)
    assert publish_destination.is_public_destination(dest) is (not private)
    assert (
        public_visibility.destination_visibility(dest)
        == {
            "PRIVATE": Visibility.NON_PUBLIC,
            "PUBLIC": Visibility.PUBLIC,
            None: Visibility.UNKNOWN,
        }[probe]
    )
    assert visibility_for_remote("git@gitlab.com:acme-eng/widget.git") == (probe or "UNKNOWN")
    assert repo_is_internal("acme-eng/widget", pr_url="https://gitlab.com/acme-eng/widget/-/merge_requests/2") is (
        private
    )


@pytest.mark.parametrize(
    "command",
    [
        "gh issue comment https://github.com/acme/widget/issues/2 --body x",
        "gh api repos/acme/widget/issues -f body=x",
        "gh issue create --repo acme/widget --body x",
        "gh issue create --body x",
    ],
)
@pytest.mark.parametrize("probe", ["PUBLIC", "PRIVATE", None])
def test_all_github_destination_forms_agree_across_visibility_consumers(
    monkeypatch: pytest.MonkeyPatch, command: str, probe: str | None
) -> None:
    _answer_probe(monkeypatch, probe)
    monkeypatch.setenv("GH_REPO", "acme/widget")
    private = probe == "PRIVATE"

    dest = publish_destination.resolve_publish_destination(command)

    assert dest is not None
    assert publish_destination.is_public_destination(dest) is (not private)
    assert target_is_public(dest.slug, dest.forge) is (not private)
    assert publish_surface.segment_target_is_private(shlex.split(command), None) is private
    assert repo_is_internal("acme/widget", pr_url="https://github.com/acme/widget/pull/2") is private


def test_a_bare_slug_is_not_assigned_the_wrong_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def record(slug: str) -> str | None:
        seen.append(slug)

    monkeypatch.setattr(_repo_visibility, "slug_visibility", record)
    assert not repo_is_internal("acme-eng/widget", pr_url="")
    assert seen == []
    assert not repo_is_internal(
        "acme-eng/widget", pr_url="https://forge.example.test/acme-eng/widget/-/merge_requests/2"
    )
    assert seen == ["forge.example.test/acme-eng/widget"]


def test_ssh_alias_uses_offline_hostname_and_unresolved_alias_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("ssh") is None:
        pytest.skip("OpenSSH is unavailable in this runner")
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text("Host gh-acct\n  HostName github.com\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("teatree.hooks.repo_visibility_cli.slug_visibility", lambda _slug: None)
    assert _repo_visibility.slug_for_remote_url("git@gh-acct:souliane/teatree.git") == "github.com/souliane/teatree"
    assert _repo_visibility.slug_for_remote_url("git@missing:souliane/teatree.git") == ""
    assert visibility_for_remote("git@missing:souliane/teatree.git") == "UNKNOWN"


def test_ssh_alias_reads_system_config_and_caches_per_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="hostname github.com\n")

    monkeypatch.setattr(_ssh_alias.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_ssh_alias, "run_bounded_group", fake_run)
    assert _repo_visibility.slug_for_remote_url("git@-alias:acme/widget.git") == "github.com/acme/widget"
    assert _repo_visibility.slug_for_remote_url("git@-alias:acme/widget.git") == "github.com/acme/widget"
    assert len(calls) == 1
    assert calls[0][-3:] == ["-G", "--", "-alias"]


def test_localhost_stays_a_host() -> None:
    assert _repo_visibility.slug_for_remote_url("ssh://git@localhost:2222/acme/widget.git") == "localhost/acme/widget"
    assert _repo_visibility.slug_for_remote_url("git@localhost:acme/widget.git") == "localhost/acme/widget"


def test_ssh_alias_timeout_stays_unknown_within_the_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def timed_out(_argv: list[str], **kwargs: object) -> None:
        calls.append(kwargs["timeout"])
        raise TimeoutExpired(["ssh", "-G"], 2)

    monkeypatch.setattr(_ssh_alias.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_ssh_alias, "run_bounded_group", timed_out)
    assert _repo_visibility.slug_for_remote_url("git@timed-alias:acme/widget.git") == ""
    assert visibility_for_remote("git@timed-alias:acme/widget.git") == "UNKNOWN"
    assert calls == [2, 2]


def test_ssh_alias_retries_after_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def retry(_argv: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutExpired(["ssh", "-G"], 2)
        return SimpleNamespace(returncode=0, stdout="hostname gitlab.com\n")

    monkeypatch.setattr(_ssh_alias.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_ssh_alias, "run_bounded_group", retry)
    assert _repo_visibility.slug_for_remote_url("git@retry-alias:acme/widget.git") == ""
    assert _repo_visibility.slug_for_remote_url("git@retry-alias:acme/widget.git") == "gitlab.com/acme/widget"
    assert calls == 2


def test_missing_ssh_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_ssh(_argv: list[str], **_kwargs: object) -> None:
        command = "ssh"
        raise FileNotFoundError(command)

    monkeypatch.setattr(_ssh_alias.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(_ssh_alias.shutil, "which", lambda _tool: None)
    monkeypatch.setattr(_ssh_alias, "run_bounded_group", missing_ssh)
    assert _repo_visibility.slug_for_remote_url("git@absent-alias:acme/widget.git") == ""
    assert visibility_for_remote("git@absent-alias:acme/widget.git") == "UNKNOWN"


def test_commit_remote_uses_its_real_host_for_the_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def probe(slug: str) -> str | None:
        asked.append(slug)
        return "PRIVATE" if slug.startswith("gitlab.com/") else None

    monkeypatch.setattr(_repo_visibility, "slug_visibility", probe)
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / "config").write_text('[remote "origin"]\n\turl = https://github.com/acme-eng/oss-lib.git\n')
    assert not publish_surface.commit_targets_private_repo(clone)
    (clone / ".git" / "config").write_text('[remote "origin"]\n\turl = git@gitlab.com:acme-eng/widget.git\n')
    assert publish_surface.commit_targets_private_repo(clone)
    assert asked == ["github.com/acme-eng/oss-lib", "gitlab.com/acme-eng/widget"]
