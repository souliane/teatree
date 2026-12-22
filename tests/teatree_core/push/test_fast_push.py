"""Integration tests for the ``t3 fast-push`` engine.

Real git repos under ``tmp_path`` with a local bare ``origin``; only the
forge CLI (network) is faked. The secret used in fixtures is assembled at
runtime so this test file never contains a literal matchable token.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import httpx
import pytest

from teatree.config.cold_reader import SettingRead
from teatree.core.authoring_credential import UnapprovableAuthorError, reset_authoring_credential_cache
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.gates import privacy_gate
from teatree.core.modelkit import gate_registry
from teatree.core.models import ConfigSetting, Ticket, Worktree
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.push import fast_push as fast_push_module
from teatree.core.push.factory_commit_identity import IDENTITY_ENV_NAMES
from teatree.core.push.fast_push import (
    LEAK_GATES,
    UNAPPROVABLE_AUTHOR_PR_REFUSAL,
    CodeHostForge,
    FastPusher,
    FastPushOutcome,
    GlabForge,
    forge_for_repo,
)
from teatree.core.push.pr_withheld import (
    EMPTY_DELTA_PR_SKIP,
    GUARD_RAIL_SHRINK_PR_REFUSAL,
    HELD_MERGE_REQUEST,
    HELD_PR_SKIP,
    OPEN_REQUEST_UNREAD_PR_SKIP,
    PR_TEXT_PR_REFUSAL,
)
from teatree.deployment_mode import MODE_SETTING, DeploymentMode
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.forge_writer.relay import ForgeWriterNoAnswerError, ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.hooks import _repo_visibility, bot_push_gate
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.utils.run import CommandFailedError, run_checked
from tests._declared_repos import declaring, entry


@dataclass
class FakeForge:
    existing_pr_url: str = ""
    created: list[dict[str, str]] = field(default_factory=list)

    def open_pr(self, *, branch: str) -> PrProbe:
        return PrProbe.of_url(self.existing_pr_url)

    def create_pr(self, *, branch: str, title: str, body: str) -> str:
        self.created.append({"branch": branch, "title": title, "body": body})
        return "https://example.invalid/pr/1"


@dataclass
class UnreadForge(FakeForge):
    def open_pr(self, *, branch: str) -> PrProbe:
        return PrProbe.unknown()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    run_checked(["git", "init", "--bare", "-b", "main", str(origin)])
    work = tmp_path / "work"
    run_checked(["git", "init", "-b", "main", str(work)])
    run_checked(["git", "config", "user.email", "agent@users.noreply.github.com"], cwd=work)
    run_checked(["git", "config", "user.name", "agent"], cwd=work)
    run_checked(["git", "remote", "add", "origin", str(origin)], cwd=work)
    (work / "README.md").write_text("seed\n")
    run_checked(["git", "add", "-A"], cwd=work)
    run_checked(["git", "commit", "-m", "seed"], cwd=work)
    run_checked(["git", "push", "-u", "origin", "main"], cwd=work)
    run_checked(["git", "checkout", "-b", "feature"], cwd=work)
    return work


@pytest.fixture(autouse=True)
def _no_visibility_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No forge CLI to probe with, and a private verdict cache — so origin's visibility is undetermined."""
    monkeypatch.setattr(_repo_visibility, "_resolve_probe_tool", lambda _tool: None)
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "viscache"))


@pytest.fixture(autouse=True)
def _recorded_owner_words_readable(db: None) -> None:
    """The PR text refusal reads the owner's recorded words before any forge write."""


def run_fast_push(repo: Path, forge: FakeForge, **kwargs: str) -> FastPushOutcome:
    return FastPusher(repo=repo, forge=forge, **kwargs).run()


def test_a_commit_made_after_the_scan_is_never_pushed(repo: Path) -> None:
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        '#!/bin/sh\nmark="$(git rev-parse --git-dir)/made"\n[ -e "$mark" ] && exit 0\ntouch "$mark"\n'
        'git commit -q --allow-empty -m "made after the scan"\n'
    )
    hook.chmod(0o755)
    (repo / "clean.txt").write_text("new work\n")

    outcome = run_fast_push(repo, FakeForge())

    assert not outcome.ok
    assert outcome.committed
    assert not outcome.pushed
    assert any(f.gate == "push-guard" and "moved since the scan" in f.detail for f in outcome.findings)
    assert "refs/heads/feature" not in run_checked(["git", "ls-remote", "origin"], cwd=repo).stdout


def test_fast_push_runs_bot_gate_before_its_hookless_push(repo: Path) -> None:
    (repo / "clean.txt").write_text("new work\n")
    with patch.object(fast_push_module, "bot_push_error", return_value="bot identity mismatch") as guard:
        outcome = run_fast_push(repo, FakeForge())

    assert not outcome.ok
    assert not outcome.committed
    assert not outcome.pushed
    assert any(finding.gate == "bot-identity" for finding in outcome.findings)
    assert guard.call_count == 1


def test_a_push_outside_every_bot_namespace_never_asks_who_signs(repo: Path) -> None:
    (repo / "clean.txt").write_text("new work\n")

    with patch.object(fast_push_module, "own_namespace_signer", side_effect=AssertionError("asked who signs")):
        outcome = run_fast_push(repo, FakeForge())

    assert outcome.ok, outcome.findings
    assert outcome.pushed


def test_fast_push_refuses_a_non_bot_proposed_commit_before_committing(repo: Path) -> None:
    (repo / "clean.txt").write_text("new work\n")
    with (
        patch.object(fast_push_module, "bot_push_error", return_value=""),
        patch.object(
            fast_push_module, "bot_proposed_commit_error", return_value="bot author and committer required"
        ) as proposed,
    ):
        outcome = run_fast_push(repo, FakeForge())

    assert not outcome.ok
    assert not outcome.committed
    assert not outcome.pushed
    assert any(finding.gate == "bot-identity" for finding in outcome.findings)
    proposed.assert_called_once()


class TestLeakGatesRefuse:
    def test_refuses_a_staged_credential_in_a_text_file(self, repo: Path) -> None:
        (repo / "notes.md").write_text("mentions ghp_forbiddenbrand01 here\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any(f.gate == "secret-scan" and f.path == "notes.md" for f in outcome.findings)
        assert not outcome.committed
        assert not outcome.pushed
        assert forge.created == []

    def test_refuses_staged_secret(self, repo: Path) -> None:
        planted = "ghp" + "_" + "a1b2c3d4e5f6a7b8c9d0"
        (repo / "config.py").write_text(f'TOKEN = "{planted}"\n')
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any(f.gate == "secret-scan" for f in outcome.findings)
        assert not outcome.pushed

    def test_refuses_a_credential_in_the_message(self, repo: Path) -> None:
        (repo / "clean.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="feat: mention ghp_forbiddenbrand01")

        assert not outcome.ok
        assert not outcome.committed


FACTORY = "Factory Bot <factory-bot@example.test>"


@pytest.fixture
def factory_identity(db: None) -> Iterator[None]:
    ConfigSetting.objects.set_value("factory_commit_identity", FACTORY)
    with patch.dict(os.environ):
        for name in IDENTITY_ENV_NAMES:
            os.environ.pop(name, None)
        yield


class TestAFactoryInstanceShipsAsTheFactory:
    def _tip_on_origin(self, repo: Path) -> str:
        origin = run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip()
        return run_checked(["git", "--git-dir", origin, "rev-parse", "feature"]).stdout.strip()

    def _signatures_on_origin(self, repo: Path) -> list[str]:
        origin = run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip()
        shown = run_checked(
            ["git", "--git-dir", origin, "log", "feature", "--not", "main", "--format=%an <%ae>|%cn <%ce>"]
        ).stdout
        return shown.splitlines()

    def _commit_earlier_work(self, repo: Path, *, written_by: str, pushed: bool) -> None:
        (repo / "earlier.py").write_text("y = 2\n")
        run_checked(["git", "add", "-A"], cwd=repo)
        name, _, email = written_by.partition(" <")
        author = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email.rstrip(">")} if written_by != "person" else {}
        run_checked(["git", "commit", "-m", "feat: earlier work"], cwd=repo, env={**os.environ, **author})
        if pushed:
            run_checked(["git", "push", "-u", "origin", "feature"], cwd=repo)

    def test_an_unpushed_factory_commit_under_a_persons_committer_reaches_the_remote_signed_by_the_factory(
        self, repo: Path, factory_identity: None
    ) -> None:
        self._commit_earlier_work(repo, written_by=FACTORY, pushed=False)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert outcome.pushed
        assert self._signatures_on_origin(repo) == [f"{FACTORY}|{FACTORY}"] * 2
        assert self._tip_on_origin(repo) == run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

    def test_a_commit_the_remote_already_holds_is_left_as_it_is_and_only_the_new_one_is_signed(
        self, repo: Path, factory_identity: None
    ) -> None:
        self._commit_earlier_work(repo, written_by="person", pushed=True)
        pushed = self._tip_on_origin(repo)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert self._signatures_on_origin(repo) == [
            f"{FACTORY}|{FACTORY}",
            "agent <agent@users.noreply.github.com>|agent <agent@users.noreply.github.com>",
        ]
        assert run_checked(["git", "rev-parse", "HEAD~1"], cwd=repo).stdout.strip() == pushed

    def test_a_main_that_moved_after_the_branch_was_cut_does_not_make_the_commits_it_holds_new(
        self, repo: Path, factory_identity: None, tmp_path: Path
    ) -> None:
        origin = run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip()
        other = tmp_path / "other"
        run_checked(["git", "clone", "-q", origin, str(other)])
        (other / "moved.py").write_text("z = 3\n")
        run_checked(["git", "add", "-A"], cwd=other)
        run_checked(["git", "-c", "user.name=p", "-c", "user.email=p@example.test", "commit", "-m", "moved"], cwd=other)
        run_checked(["git", "push", "-q", "origin", "main"], cwd=other)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert outcome.pushed
        assert self._signatures_on_origin(repo) == [f"{FACTORY}|{FACTORY}"]

    def test_a_remote_whose_heads_cannot_be_listed_refuses_the_push_and_rewrites_nothing(
        self, repo: Path, factory_identity: None, tmp_path: Path
    ) -> None:
        self._commit_earlier_work(repo, written_by=FACTORY, pushed=True)
        run_checked(["git", "remote", "set-url", "origin", str(tmp_path / "no-such-repository")], cwd=repo)
        (repo / "feature.py").write_text("x = 1\n")
        local = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok
        assert not outcome.committed
        assert not outcome.pushed
        [finding] = outcome.findings
        assert finding.gate == "push-range"
        assert "could not list the heads of the remote" in finding.detail
        assert "nothing was pushed" in finding.detail
        assert run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip() == local

    def test_an_unpushed_commit_a_person_wrote_refuses_the_push_naming_it_and_rewrites_nothing(
        self, repo: Path, factory_identity: None
    ) -> None:
        self._commit_earlier_work(repo, written_by="person", pushed=False)
        (repo / "feature.py").write_text("x = 1\n")
        local = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok
        assert not outcome.pushed
        [finding] = outcome.findings
        assert finding.gate == "bot-identity"
        assert "a person wrote" in finding.detail
        assert "agent <agent@users.noreply.github.com>" in finding.detail
        assert FACTORY in finding.detail
        assert run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip() == local

    def test_an_instance_without_a_factory_identity_leaves_the_branch_as_it_is(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")

        run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert self._signatures_on_origin(repo) == [
            "agent <agent@users.noreply.github.com>|agent <agent@users.noreply.github.com>"
        ]


OWNER_LOGIN = "an-owner"
OWNER = "An Owner <an.owner@work.example.test>"
# A relative remote path: its slug names the person's namespace on a forge host while git pushes to a bare repository.
OWN_NAMESPACE = f"gitlab.example.test/{OWNER_LOGIN}/smoke.git"


class TestAPersonalInstanceFastPushesOnlyItsPersonsCommitsToTheirOwnNamespace:
    @pytest.fixture
    def own_namespace(self, repo: Path, db: None) -> Iterator[Path]:
        run_checked(["git", "init", "-q", "--bare", "-b", "main", str(repo / OWN_NAMESPACE)])
        (repo / ".git" / "info" / "exclude").write_text("/gitlab.example.test/\n")
        run_checked(["git", "remote", "set-url", "origin", OWN_NAMESPACE], cwd=repo)
        run_checked(["git", "push", "-q", "origin", "main"], cwd=repo)
        held = RemoteHoldings(tips=(run_checked(["git", "rev-parse", "main"], cwd=repo).stdout.strip(),), listed=True)
        read_setting = bot_push_gate.cold_reader.read_setting_confirmed

        def own_login_is_a_bot_namespace(key: str) -> SettingRead:
            if key == DERIVED_IDENTITIES_KEY:
                return SettingRead({"gitlab.example.test": [OWNER_LOGIN]}, readable=True)
            return read_setting(key)

        with (
            patch.dict(os.environ, {MODE_SETTING: DeploymentMode.PERSONAL}),
            patch.object(bot_push_gate.cold_reader, "read_setting_confirmed", own_login_is_a_bot_namespace),
            patch.object(bot_push_gate, "_credential_login", return_value=OWNER_LOGIN),
            patch.object(bot_push_gate, "remote_holdings", return_value=held),
        ):
            for name in IDENTITY_ENV_NAMES:
                os.environ.pop(name, None)
            yield repo / OWN_NAMESPACE

    def _commit_earlier_work(self, repo: Path, *, written_by: str) -> None:
        (repo / "earlier.py").write_text("y = 2\n")
        run_checked(["git", "add", "-A"], cwd=repo)
        name, _, email = written_by.partition(" <")
        signed = {
            f"GIT_{role}_{part}": value
            for role in ("AUTHOR", "COMMITTER")
            for part, value in (("NAME", name), ("EMAIL", email.rstrip(">")))
        }
        run_checked(["git", "commit", "-q", "-m", "feat: earlier work"], cwd=repo, env={**os.environ, **signed})

    def test_the_persons_commits_reach_their_namespace(self, repo: Path, own_namespace: Path) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", OWNER)
        self._commit_earlier_work(repo, written_by=OWNER)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        shown = run_checked(["git", "--git-dir", str(own_namespace), "log", "feature", "--format=%an <%ae>|%cn <%ce>"])
        assert shown.stdout.splitlines()[:2] == [f"{OWNER}|{OWNER}"] * 2

    def test_a_commit_someone_else_wrote_is_refused(self, repo: Path, own_namespace: Path) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", OWNER)
        self._commit_earlier_work(repo, written_by="A Colleague <colleague@example.test>")
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok
        assert not outcome.pushed
        assert [finding.gate for finding in outcome.findings] == ["bot-identity"]

    def test_with_no_identity_declared_even_a_commit_named_after_the_login_is_refused(
        self, repo: Path, own_namespace: Path
    ) -> None:
        run_checked(["git", "config", "user.name", OWNER_LOGIN], cwd=repo)
        run_checked(["git", "config", "user.email", f"{OWNER_LOGIN}@elsewhere.example.test"], cwd=repo)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok
        assert not outcome.pushed
        [finding] = outcome.findings
        assert finding.gate == "bot-identity"
        assert "the factory_commit_identity setting is empty" in finding.detail


class TestCleanPush:
    @pytest.mark.parametrize(
        ("update", "expected_detail"),
        [
            ("-d refs/heads/feature", "has no refs/heads/feature"),
            ("refs/heads/feature refs/heads/main", "not the judged commit"),
        ],
    )
    def test_a_remote_that_moves_the_pushed_head_leaves_the_pr_alone(
        self, repo: Path, update: str, expected_detail: str
    ) -> None:
        remote = Path(run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip())
        hook = remote / "hooks" / "post-receive"
        hook.write_text(f"#!/bin/sh\ngit update-ref {update}\n")
        hook.chmod(0o755)
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge(existing_pr_url="https://example.invalid/pr/7")

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert outcome.committed
        assert not outcome.ok
        assert not outcome.pushed
        assert outcome.pr_url == ""
        assert not forge.created
        assert expected_detail in outcome.findings[0].detail

    def test_pushes_and_creates_pr(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="feat: clean change", remaining="wire the CLI flag")

        assert outcome.ok
        assert outcome.committed
        assert outcome.pushed
        assert outcome.pr_action == "created"
        assert outcome.pr_url == "https://example.invalid/pr/1"
        remote_heads = run_checked(["git", "ls-remote", "--heads", "origin", "feature"], cwd=repo).stdout
        assert "refs/heads/feature" in remote_heads
        assert forge.created[0]["title"] == "feat: clean change"
        assert "REMAINING:" in forge.created[0]["body"]
        assert "wire the CLI flag" in forge.created[0]["body"]

    def test_an_open_pr_gets_the_push_and_keeps_its_text(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge(existing_pr_url="https://example.invalid/pr/7")

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert outcome.ok
        assert outcome.pr_action == "updated"
        assert outcome.pr_url == "https://example.invalid/pr/7"
        assert forge.created == []

    def test_an_open_pr_lookup_that_cannot_be_read_opens_nothing_and_says_so(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = UnreadForge()

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert (outcome.pushed, outcome.pr_action) == (True, OPEN_REQUEST_UNREAD_PR_SKIP)
        assert "could not be read" in outcome.pr_skip_reason
        assert forge.created == []

    def test_a_new_pr_is_titled_and_described_by_the_whole_change_not_the_checkpoint(self, repo: Path) -> None:
        _commit(repo, "feature.py", "x = 1\n", "feat: the real change\n\nIt adds the feature.")
        (repo / "notes.txt").write_text("half done\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="chore(wip): fast-push checkpoint (feature)")

        assert outcome.pr_action == "created"
        assert forge.created[0]["title"] == "feat: the real change"
        assert "- feat: the real change" in forge.created[0]["body"]
        assert "- chore(wip): fast-push checkpoint (feature)" in forge.created[0]["body"]

    def test_auto_message_when_none_given(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert outcome.ok
        subject = run_checked(["git", "log", "-1", "--format=%s"], cwd=repo).stdout.strip()
        assert "fast-push" in subject
        assert "feature" in subject

    def test_refuses_on_default_branch(self, repo: Path) -> None:
        run_checked(["git", "checkout", "main"], cwd=repo)
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any("default branch" in f.detail for f in outcome.findings)
        assert not outcome.committed

    def test_refuses_when_default_branch_unresolvable(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")

        with patch("teatree.utils.git_default_branch.default_branch", side_effect=RuntimeError("boom")):
            outcome = run_fast_push(repo, FakeForge())

        assert not outcome.ok
        assert any(f.gate == "branch-guard" and "fail closed" in f.detail for f in outcome.findings)
        assert not outcome.committed
        assert not outcome.pushed


OPEN_OBLIGATION = 12


@pytest.fixture
def ledger() -> Iterator[None]:
    with patch.dict(gate_registry._REGISTRY):
        gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == OPEN_OBLIGATION)
        yield


@pytest.mark.usefixtures("ledger")
class TestADeferringPullRequestTextIsNeverWrittenToTheForge:
    def test_a_remaining_section_that_defers_withholds_the_pr_write_and_the_push_still_lands(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="feat: clean change", remaining="the retry comes later")

        assert outcome.pushed
        assert outcome.pr_action == PR_TEXT_PR_REFUSAL
        assert "defers work" in outcome.pr_refusal
        assert forge.created == []

    def test_the_same_text_citing_an_open_obligation_is_written(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(
            repo, forge, message="feat: clean change", remaining=f"the retry comes later: obligation:{OPEN_OBLIGATION}"
        )

        assert outcome.pr_action == "created"
        assert outcome.pr_refusal == ""
        assert len(forge.created) == 1

    def test_a_text_the_public_targets_findings_refuse_is_withheld_and_the_push_still_lands(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        with patch(
            "teatree.core.gates.pr_creation_refusal.refusal_for_pr_generic_findings", return_value="generic:email"
        ) as findings:
            outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert (outcome.pushed, outcome.pr_action, outcome.pr_refusal) == (True, PR_TEXT_PR_REFUSAL, "generic:email")
        assert forge.created == []
        assert findings.call_args.kwargs["title"] == "feat: clean change"

    def test_an_open_pr_is_not_written_whatever_the_checkpoint_says(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge(existing_pr_url="https://example.invalid/pr/7")

        outcome = run_fast_push(repo, forge, message="feat: clean change", remaining="the retry comes later")

        assert (outcome.pushed, outcome.pr_action, outcome.pr_refusal) == (True, "updated", "")


def _serve_origin_as_the_forge(repo: Path, tmp_path: Path, *, slug: str) -> None:
    """Origin reads as the forge's SSH address, and git's SSH program serves it from the local bare repository."""
    forge = tmp_path / "forge"
    (forge / slug).parent.mkdir(parents=True)
    (tmp_path / "origin.git").rename(forge / f"{slug}.git")
    ssh = tmp_path / "forge-ssh"
    ssh.write_text(f'#!/bin/sh\nfor command; do :; done\ncd "{forge}" && exec sh -c "$command"\n', encoding="utf-8")
    ssh.chmod(0o755)
    for key, value in (("core.sshCommand", str(ssh)), ("ssh.variant", "simple")):
        run_checked(["git", "config", key, value], cwd=repo)
    run_checked(["git", "remote", "set-url", "origin", f"git@github.com:{slug}.git"], cwd=repo)


class TestTheBranchOwnersWaitWithholdsTheNewPullRequest:
    def test_a_live_claim_whose_repository_is_unconfirmed_pushes_and_opens_nothing(self, repo: Path) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://github.com/souliane/teatree/issues/873")
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="feature",
            extra={"worktree_path": str(repo)},
        )
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert (outcome.pushed, outcome.pr_action) == (True, HELD_PR_SKIP)
        assert outcome.pr_skip_reason == f"{HELD_MERGE_REQUEST}its branch owner to be confirmed"
        assert forge.created == []

    def test_the_owners_hold_on_a_forge_origin_lands_the_push_and_opens_nothing(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _serve_origin_as_the_forge(repo, tmp_path, slug="souliane/teatree")
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://github.com/souliane/teatree/issues/873",
            extra={"pr_open_hold": {"reason": "the owner's answer"}},
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="feature",
            extra={"worktree_path": str(repo)},
        )
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        with declaring([entry("teatree", "souliane/teatree", forge="github")]):
            outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert (outcome.pushed, outcome.pr_action) == (True, HELD_PR_SKIP), outcome
        assert outcome.pr_skip_reason == f"{HELD_MERGE_REQUEST}the owner's answer"
        assert forge.created == []
        assert "refs/heads/feature" in run_checked(["git", "ls-remote", "--heads", "origin"], cwd=repo).stdout


class TestHooklessFastPush:
    def test_executes_the_leak_gates_and_bot_identity_guard(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.executed_gates == (*LEAK_GATES, "bot-identity")
        assert outcome.executed_gates == ("secret-scan", "bot-identity")

    def test_bypasses_repo_hook_chain(self, repo: Path) -> None:
        hooks = repo / ".git" / "hooks"
        sentinel = repo / "hook-ran.sentinel"
        for name in ("pre-commit", "pre-push"):
            hook = hooks / name
            hook.write_text(f"#!/bin/sh\ntouch {sentinel}\nexit 1\n")
            hook.chmod(0o755)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok
        assert outcome.committed
        assert outcome.pushed
        assert not sentinel.exists()


class TestForgeResolution:
    def test_unknown_remote_skips_pr_but_pushes(self, repo: Path) -> None:
        (repo / "feature.py").write_text("x = 1\n")

        outcome = FastPusher(repo=repo, message="feat: clean change").run()

        assert outcome.ok
        assert outcome.pushed
        assert outcome.pr_action == "skipped"
        assert outcome.pr_url == ""

    @pytest.mark.parametrize(
        ("remote", "client"),
        [("https://gitlab.com/acme/widgets.git", GlabForge), ("https://github.com/acme/widgets.git", CodeHostForge)],
    )
    def test_each_forge_remote_resolves_its_client(self, repo: Path, remote: str, client: type) -> None:
        run_checked(["git", "remote", "set-url", "origin", remote], cwd=repo)
        assert isinstance(forge_for_repo(repo), client)

    def test_a_github_pull_request_opens_through_the_repo_s_code_host_with_the_instance_labels(
        self, repo: Path
    ) -> None:
        run_checked(["git", "remote", "set-url", "origin", "https://github.com/acme/widgets.git"], cwd=repo)
        host = MagicMock()
        host.create_pr.return_value = {"web_url": "https://github.com/acme/widgets/pull/3"}
        with (
            patch("teatree.core.push.fast_push.code_host_for_writing", return_value=host),
            patch("teatree.core.push.fast_push.authorized_pr_host", side_effect=lambda found, _repo: found),
            patch("teatree.core.push.fast_push.with_instance_labels", return_value=["factory"]),
        ):
            url = CodeHostForge(repo).create_pr(branch="feature", title="feat: a change", body="why")

        assert url == "https://github.com/acme/widgets/pull/3"
        spec = host.create_pr.call_args.args[0]
        assert (spec.branch, spec.title, spec.description, spec.labels) == (
            "feature",
            "feat: a change",
            "why",
            ["factory"],
        )

    def test_a_github_repo_with_no_host_refuses_the_pull_request_by_name(self, repo: Path) -> None:
        with (
            patch("teatree.core.push.fast_push.code_host_for_writing", return_value=None),
            patch("teatree.core.push.fast_push.authorized_pr_host", return_value="no code host configured"),
            pytest.raises(UnapprovableAuthorError, match="no code host configured"),
        ):
            CodeHostForge(repo).create_pr(branch="feature", title="feat: a change", body="why")

    def test_no_remote_resolves_none(self, tmp_path: Path) -> None:
        bare = tmp_path / "no-remote"
        run_checked(["git", "init", "-b", "main", str(bare)])
        assert forge_for_repo(bare) is None


class TestForgeCliCommands:
    @pytest.fixture(autouse=True)
    def _routed_tokens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def resolve(_repo: str, *, credential: str) -> ForgeTokenResolution:
            return ForgeTokenResolution(credential, "test", ForgeTokenState.TOKEN, token="routed-token")

        monkeypatch.setattr("teatree.core.forge_pr_probe.resolve_repo_token", resolve)
        monkeypatch.setattr("teatree.core.push.fast_push.resolve_repo_token", resolve)

    def _completed(self, stdout: str, returncode: int = 0) -> CompletedProcess[str]:
        return CompletedProcess(args=["stub"], returncode=returncode, stdout=stdout, stderr="")

    def test_glab_find_and_create(self, tmp_path: Path) -> None:
        # ``open_pr`` reads over the GitLab HTTP API, not ``glab``: the deploy image
        # declares no ``glab``, yet a bind-mounted ``~/.local/bin`` may still supply one, so a
        # probe must not rest on absence — the writes asserted below still shell out to it.
        forge = GlabForge(tmp_path)
        with patch("teatree.core.forge_pr_probe._open_pr_url", return_value="https://gl/mr/7"):
            assert forge.open_pr(branch="b") == PrProbe.found("https://gl/mr/7")
        with patch("teatree.core.forge_pr_probe._open_pr_url", return_value=None):
            assert forge.open_pr(branch="b") == PrProbe.unknown()
        with (
            patch("teatree.core.push.fast_push.git.remote_url", return_value="https://gitlab.com/example/repo.git"),
            patch(
                "teatree.core.push.fast_push.run_checked",
                side_effect=[
                    self._completed('{"path_with_namespace": "example/renamed-repo"}'),
                    self._completed("created https://gl/mr/8\n"),
                ],
            ) as run,
        ):
            assert forge.create_pr(branch="b", title="t", body="d") == "https://gl/mr/8"
        assert run.call_args_list[0].args[0] == ["glab", "api", "projects/example%2Frepo", "--hostname", "gitlab.com"]
        assert run.call_args_list[1].args[0][:3] == ["glab", "mr", "create"]
        assert "https://gitlab.com/example/renamed-repo" in run.call_args_list[1].args[0]


def _commit(repo: Path, filename: str, content: str, message: str, *, email: str = "") -> None:
    (repo / filename).write_text(content)
    run_checked(["git", "add", "-A"], cwd=repo)
    cmd = ["git", "-c", f"user.email={email}"] if email else ["git"]
    run_checked([*cmd, "commit", "-m", message], cwd=repo)


def _merge_forward(repo: Path, *, main_content: str) -> None:
    """Advance ``main`` with *main_content*, publish it, and merge it into ``feature``.

    The shape: everything the merge carries in is ALREADY public, so a range that
    re-judges it turns every ordinary merge-forward into a refusal.
    """
    run_checked(["git", "checkout", "main"], cwd=repo)
    _commit(repo, "prior.txt", main_content, "prior PR merged on main")
    run_checked(["git", "push", "origin", "main"], cwd=repo)
    run_checked(["git", "checkout", "feature"], cwd=repo)
    run_checked(["git", "merge", "origin/main", "-m", "merge origin/main into feature"], cwd=repo)


CO_AUTHOR = "Co-Authored-By: A Person <a.person@example.test>"


class TestABannedTrailerIsRefusedBeforeAnythingIsPushed:
    def _nothing_left(self, repo: Path, outcome: FastPushOutcome) -> None:
        assert not outcome.ok
        assert not outcome.committed
        assert not outcome.pushed
        assert run_checked(["git", "diff", "--cached", "--name-only"], cwd=repo).stdout == ""
        assert "feature" not in run_checked(["git", "ls-remote", "--heads", "origin"], cwd=repo).stdout

    def test_a_co_author_line_in_an_unpushed_commit_is_refused_naming_the_commit_and_the_line(
        self,
        repo: Path,
    ) -> None:
        _commit(repo, "a.py", "x = 1\n", f"feat: a\n\n{CO_AUTHOR}")
        (repo / "b.py").write_text("y = 2\n")
        unpushed = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

        outcome = run_fast_push(repo, FakeForge(), message="feat: b")

        self._nothing_left(repo, outcome)
        [finding] = outcome.findings
        assert finding.gate == "banned-trailers"
        assert unpushed[:10] in finding.detail
        assert CO_AUTHOR in finding.detail

    def test_a_co_author_line_in_the_checkpoint_message_is_refused(self, repo: Path) -> None:
        (repo / "b.py").write_text("y = 2\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: b", remaining=CO_AUTHOR)

        self._nothing_left(repo, outcome)
        [finding] = outcome.findings
        assert finding.gate == "banned-trailers"
        assert "the message of the commit this call makes" in finding.detail

    def test_a_trailer_in_a_commit_the_remote_already_holds_is_not_answered_for(
        self,
        repo: Path,
    ) -> None:
        _commit(repo, "a.py", "x = 1\n", f"feat: a\n\n{CO_AUTHOR}")
        run_checked(["git", "push", "-u", "origin", "feature"], cwd=repo)
        (repo / "b.py").write_text("y = 2\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: b")

        assert outcome.ok, outcome.findings
        assert outcome.pushed


class TestTheGatesScanThePushRangeNotJustTheStagedDelta:
    """``git push --no-verify`` delivers every committed-but-unpushed commit.

    Content gates scan the whole push range, including commits made in earlier turns.
    """

    def test_a_secret_in_a_committed_unpushed_commit_is_refused(self, repo: Path) -> None:
        planted = "ghp" + "_" + "a1b2c3d4e5f6a7b8c9d0"
        _commit(repo, "config.py", f'TOKEN = "{planted}"\n', "chore: wip checkpoint")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed
        assert (
            "refs/heads/feature"
            not in run_checked(["git", "ls-remote", "--heads", "origin", "feature"], cwd=repo).stdout
        )

    def test_a_credential_in_an_unpushed_commit_message_is_refused(self, repo: Path) -> None:
        # The hook judges commit MESSAGES in the range too — they reach public history
        # exactly like file content.
        _commit(repo, "clean.py", "x = 1\n", "feat: wire up ghp_forbiddenbrand01 support")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_credential_in_an_unpushed_commit_diff_is_refused(self, repo: Path) -> None:
        _commit(repo, "notes.md", "mentions ghp_forbiddenbrand01 here\n", "docs: notes")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge)

        assert not outcome.ok
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_push_range_git_cannot_walk_is_a_hard_refusal(self, repo: Path) -> None:
        # A range nothing can bound is refused, never skipped: `git log` failing is a scan that did not happen.
        (repo / "feature.py").write_text("x = 1\n")

        with patch("teatree.core.push.push_range._git_output", return_value=None):
            outcome = run_fast_push(repo, FakeForge())

        assert not outcome.ok
        assert any(f.gate == "push-range" for f in outcome.findings), outcome.findings
        assert not outcome.committed
        assert not outcome.pushed


class TestThePushRangeDoesNotReJudgeAlreadyPublicHistory:
    """The port of ``_remote_sha_is_trusted_base`` + the hook's merge-forward handling.

    Naive range scanning re-judges ``main``'s own history, so every merge-forward push
    refuses. The range is HEAD minus every already-public tip — ``origin/<default>`` and,
    when the branch exists on the remote, its own tip — never a linear span.
    """

    def test_a_merge_forward_carrying_a_finding_on_main_is_allowed(self, repo: Path) -> None:
        _merge_forward(repo, main_content="a prior PR mentioning ghp_forbiddenbrand01\n")
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert outcome.pushed

    def test_a_branch_finding_on_top_of_a_merge_forward_still_refuses(self, repo: Path) -> None:
        _merge_forward(repo, main_content="a clean prior line\n")
        _commit(repo, "leak.md", "mentions ghp_forbiddenbrand01 here\n", "docs: add notes")

        outcome = run_fast_push(repo, FakeForge())

        assert not outcome.ok
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings

    def test_an_already_pushed_branch_commit_is_not_re_judged(self, repo: Path) -> None:
        # The branch's own remote tip is a public tip too: a commit already on
        # `origin/feature` is not newly exposed by this push, so it is out of range.
        _commit(repo, "old.md", "mentions ghp_forbiddenbrand01 here\n", "docs: ghp_forbiddenbrand01 notes")
        run_checked(["git", "push", "-u", "origin", "feature"], cwd=repo)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert outcome.pushed


class TestThePushRangeNeverTrustsALocalTrackingRef:
    """``t3 fast-push`` bypasses the hook, so its own range has to be as hard to empty as the hook's.

    A remote-tracking ref is a file the pusher can write, and one that says ``origin/main`` already holds the
    unpushed leak empties the range. The range is what the remote lists at the URL the push goes to, from the same
    ``teatree.hooks.remote_holds`` the pre-push hook runs.
    """

    def _leak_committed(self, repo: Path) -> None:
        _commit(repo, "notes.md", "mentions ghp_forbiddenbrand01 here\n", "docs: notes")

    def test_a_planted_tracking_ref_does_not_empty_the_range(self, repo: Path) -> None:
        self._leak_committed(repo)
        head = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
        run_checked(["git", "update-ref", "refs/remotes/origin/main", head], cwd=repo)
        run_checked(["git", "update-ref", "refs/remotes/origin/feature", head], cwd=repo)

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the planted refs emptied the range"
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_url_rewrite_that_splits_the_listing_from_the_push_refuses_the_push(
        self, repo: Path, tmp_path: Path
    ) -> None:
        self._leak_committed(repo)
        origin = tmp_path / "origin.git"
        fake = tmp_path / "fake.git"
        run_checked(["git", "clone", "--bare", str(repo), str(fake)])
        run_checked(["git", "config", f"url.{fake}.insteadOf", str(origin)], cwd=repo)
        run_checked(["git", "config", f"url.{origin}.pushInsteadOf", str(origin)], cwd=repo)

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the listing read the fake repository while the push went to the real one"
        assert not outcome.pushed
        [finding] = outcome.findings
        assert finding.gate == "push-range"
        assert "insteadOf" in finding.detail


class TestRepoLocalGitStateDoesNotBlankWhatFastPushReads:
    """A textconv driver or a replace ref lives in ``.git`` and changes what git shows, tracked files untouched."""

    @staticmethod
    def _blank_textconv(repo: Path, tmp_path: Path, pattern: str) -> None:
        blank = tmp_path / "blank.sh"
        blank.write_text("#!/bin/sh\nexit 0\n")
        blank.chmod(0o755)
        run_checked(["git", "config", "diff.blank.textconv", str(blank)], cwd=repo)
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_text(f"{pattern} diff=blank\n")

    def test_a_textconv_driver_does_not_blank_the_committed_range(self, repo: Path, tmp_path: Path) -> None:
        _commit(repo, "notes.md", "mentions ghp_forbiddenbrand01 here\n", "docs: notes")
        self._blank_textconv(repo, tmp_path, "notes.md")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the converted patch emptied what the gates read"
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_textconv_driver_does_not_blank_the_staged_diff(self, repo: Path, tmp_path: Path) -> None:
        self._blank_textconv(repo, tmp_path, "notes.md")
        (repo / "notes.md").write_text("mentions ghp_forbiddenbrand01 here\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the converted staged diff emptied what the gates read"
        assert {f.gate for f in outcome.findings} >= {"secret-scan"}, outcome.findings
        assert not outcome.pushed

    def test_a_replaced_commit_does_not_hide_the_range(self, repo: Path) -> None:
        _commit(repo, "notes.md", "mentions ghp_forbiddenbrand01 here\n", "docs: notes")
        leak = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
        clean = run_checked(
            ["git", "commit-tree", f"{leak}~1^{{tree}}", "-p", f"{leak}~1", "-m", "a clean stand-in"], cwd=repo
        ).stdout.strip()
        run_checked(["git", "replace", leak, clean], cwd=repo)
        (repo / "notes.md").unlink()

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the replacement commit hid the leak from the range"
        assert not outcome.pushed

    def test_a_replaced_commit_does_not_hide_a_header_of_its_object(self, repo: Path) -> None:
        leak = _hand_made_commit(repo, _HandMade(author="ghp_forbiddenbrand01"))
        clean = run_checked(
            ["git", "commit-tree", f"{leak}^{{tree}}", "-p", f"{leak}~1", "-m", "a clean stand-in"], cwd=repo
        ).stdout.strip()
        run_checked(["git", "replace", leak, clean], cwd=repo)

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the replacement commit hid the header of the object from the whole-object read"
        assert not outcome.pushed


class TestACommitMessageIsReadAsStoredAndAsDecoded:
    """A commit's ``encoding`` header travels with the pushed object, so what git decodes is not all the remote holds.

    ``i18n.commitEncoding=UTF-16LE`` on plain bytes makes ``git log`` re-decode them into noise while the pushed object
    still carries the message.
    """

    @staticmethod
    def _commit_message(repo: Path, tmp_path: Path, message: bytes, *config: str) -> None:
        (repo / "a.txt").write_text("a clean line\n")
        run_checked(["git", "add", "a.txt"], cwd=repo)
        message_file = tmp_path / "message.txt"
        message_file.write_bytes(message)
        subprocess.run(  # bytes, not text: git echoes the subject in the commit's own encoding
            [str(shutil.which("git")), *config, "commit", "--cleanup=verbatim", "-F", str(message_file)],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    def test_a_wrong_encoding_header_does_not_hide_a_leaking_message(self, repo: Path, tmp_path: Path) -> None:
        self._commit_message(
            repo, tmp_path, b"release notes mention ghp_forbiddenbrand01 here\n", "-c", "i18n.commitEncoding=UTF-16LE"
        )

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the message landed behind a wrong encoding header"
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed


class TestATermInAPathOrABranchNameIsRefused:
    """A credential can also ride out as a file path (new, renamed, deleted) or as the branch name."""

    @pytest.mark.parametrize("change", ["new", "rename", "delete"])
    def test_a_path_with_a_term_is_refused(self, repo: Path, change: str) -> None:
        if change == "new":
            (repo / "ghp_forbiddenbrand01.txt").write_text("a clean line\n")
        elif change == "rename":
            run_checked(["git", "mv", "README.md", "ghp_forbiddenbrand01.md"], cwd=repo)
        else:
            _commit(repo, "ghp_forbiddenbrand01.txt", "a clean line\n", "docs: add a file")
            run_checked(["git", "push", "origin", "feature"], cwd=repo)
            (repo / "ghp_forbiddenbrand01.txt").unlink()

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, f"a {change} path with a term landed"
        assert not outcome.pushed

    def test_a_branch_name_with_a_term_is_refused(self, repo: Path) -> None:
        run_checked(["git", "checkout", "-b", "ghp_forbiddenbrand01-fix"], cwd=repo)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "a branch name with a term landed"
        assert not outcome.pushed


@dataclass(frozen=True)
class _HandMade:
    """What a hand-made commit object carries beyond ``git commit``'s own output."""

    author: str = "agent"
    committer: str = "agent"
    author_email: str = ""
    committer_email: str = ""
    header: str = ""
    blank_line: bool = False
    second_parent: str = ""


def _hand_made_commit(repo: Path, plant: _HandMade | None = None) -> str:
    """Write a commit object by hand on ``HEAD``'s tree and move the branch onto it; the object may end in a header."""
    plant = plant or _HandMade()
    config_email = run_checked(["git", "config", "user.email"], cwd=repo).stdout.strip()
    tree = run_checked(["git", "rev-parse", "HEAD^{tree}"], cwd=repo).stdout.strip()
    parents = [run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()]
    parents += [plant.second_parent] if plant.second_parent else []
    lines = [f"tree {tree}", *(f"parent {parent}" for parent in parents)]
    lines += [f"author {plant.author} <{plant.author_email or config_email}> 1700000000 +0000"]
    lines += [f"committer {plant.committer} <{plant.committer_email or config_email}> 1700000000 +0000"]
    text = "\n".join(lines) + "\n"
    text += f"{plant.header}\n" if plant.header else ""
    text += "\na clean message\n" if (plant.blank_line or not plant.header) else ""
    sha = run_checked(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo, stdin_text=text).stdout.strip()
    run_checked(["git", "update-ref", "refs/heads/feature", sha], cwd=repo)
    return sha


#: A secret-shaped login: the identity rule accepts any ``[A-Za-z0-9-]+@users.noreply.github.com``, and ``sk-`` fits it.
_DISGUISED = "sk" + "-" + "A" * 24 + "@users.noreply.github.com"


class TestACommitObjectIsReadWholeNotOnlyItsMessage:
    """A commit object carries more text than its message: extra headers and the author and committer names.

    Those travel with the pushed object and no CI job reads commit objects, so the scan reads each whole
    object with only the noreply domain cut: a noreply address is no finding, while a
    secret or a home path in a header, or in the login before that domain, is refused.
    """

    @pytest.mark.parametrize(
        "plant",
        [
            {"header": "x-note mentions ghp_forbiddenbrand01"},
            {"author": "ghp_forbiddenbrand01"},
            {"committer": "ghp_forbiddenbrand01"},
        ],
        ids=["extra-header", "author-name", "committer-name"],
    )
    def test_a_term_in_a_header_is_refused(self, repo: Path, plant: dict[str, str]) -> None:
        _hand_made_commit(repo, _HandMade(**plant))

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the term landed in a commit header"
        assert any(f.gate == "secret-scan" for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    @pytest.mark.parametrize("shape", ["with-a-message", "without-a-blank-line"])
    @pytest.mark.parametrize(
        ("header", "category"),
        [
            ("x-note token " + "glpat" + "-" + "X" * 16, "api_key"),
            ("x-note see " + "/home/" + "someone" + "/secret", "home_path"),
        ],
        ids=["secret", "home-path"],
    )
    def test_a_secret_or_a_home_path_in_a_header_is_refused(
        self, repo: Path, header: str, category: str, shape: str
    ) -> None:
        """Every detector reads the object; the same value in a message is refused."""
        _hand_made_commit(repo, _HandMade(header=header, blank_line=shape == "with-a-message"))

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the value landed in a commit header"
        assert any(f.gate == "secret-scan" and category in f.detail for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_clean_merge_commit_passes(self, repo: Path) -> None:
        """Anti-vacuity: a merge has two ``parent`` lines and a noreply committer, and is no finding either."""
        _commit(repo, "own.py", "y = 0\n", "feat: a clean change of the branch's own")
        _merge_forward(repo, main_content="a clean prior line\n")
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings

    @pytest.mark.parametrize(
        "plant",
        [
            _HandMade(author_email=_DISGUISED),
            _HandMade(committer_email=_DISGUISED),
            _HandMade(header=f"author y <{_DISGUISED}> 1700000000 +0000"),
            _HandMade(
                header="\n".join(
                    [
                        "gpgsig -----BEGIN PGP SIGNATURE-----",
                        f" author y <{_DISGUISED}> 1700000000 +0000",
                        " -----END PGP SIGNATURE-----",
                    ]
                )
            ),
        ],
        ids=["author", "committer", "duplicate-author-line", "line-mimicking-an-identity-inside-a-signature"],
    )
    def test_a_secret_shaped_login_is_refused_though_the_domain_is_noreply(self, repo: Path, plant: _HandMade) -> None:
        """Only the exact ``@users.noreply.github.com`` is hidden from the detectors, not the login in front of it."""
        _hand_made_commit(repo, plant)

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert not outcome.ok, "the token landed as a noreply login"
        assert any(f.gate == "secret-scan" and "api_key" in f.detail for f in outcome.findings), outcome.findings
        assert not outcome.pushed

    def test_a_clean_merge_of_a_signed_tag_passes(self, repo: Path) -> None:
        """Git copies the tag's ``tagger`` line, indented, into a ``mergetag`` header: a noreply address, no finding."""
        email = run_checked(["git", "config", "user.email"], cwd=repo).stdout.strip()
        run_checked(["git", "checkout", "-b", "side"], cwd=repo)
        _commit(repo, "side.txt", "a clean side line\n", "side work")
        side = run_checked(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
        run_checked(["git", "checkout", "feature"], cwd=repo)
        mergetag = "\n".join(
            [
                f"mergetag object {side}",
                " type commit",
                " tag v1",
                f" tagger Dev <{email}> 1700000000 +0000",
                " ",
                " a clean signed tag",
                " -----BEGIN PGP SIGNATURE-----",
                " ",
                " PLACEHOLDERSIGNATUREBLOCKNOTAREALSIGNATURE",
                " -----END PGP SIGNATURE-----",
            ]
        )
        _hand_made_commit(repo, _HandMade(second_parent=side, header=mergetag, blank_line=True))

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings

    def test_a_clean_hand_made_commit_passes(self, repo: Path) -> None:
        """Anti-vacuity: the same object shape with nothing in it is not a finding, noreply identities included."""
        _hand_made_commit(repo)

        outcome = run_fast_push(repo, FakeForge(), message="feat: clean change")

        assert outcome.ok, outcome.findings
        assert outcome.pushed


def _branch_work_lands_on_main_then_merges_back(repo: Path) -> None:
    """The shape: the branch's content reaches ``main`` under a different SHA.

    ``feature`` is then ahead of ``origin/main`` by SHA and by nothing else, so the
    pull request it would open carries zero files.
    """
    content = "def parse(text):\n    return text.strip()\n"
    _commit(repo, "parse.py", content, "feat: parse")
    run_checked(["git", "checkout", "main"], cwd=repo)
    _commit(repo, "parse.py", content, "feat: parse (#1)")
    run_checked(["git", "push", "origin", "main"], cwd=repo)
    run_checked(["git", "checkout", "feature"], cwd=repo)
    run_checked(["git", "merge", "origin/main", "-m", "merge origin/main into feature"], cwd=repo)


class TestEmptyDeltaPrGuard:
    """The third PR-opening chokepoint obeys the rule of the other two."""

    def test_no_pr_is_created_when_the_branch_delta_is_empty(self, repo: Path) -> None:
        _branch_work_lands_on_main_then_merges_back(repo)
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="chore: checkpoint")

        assert forge.created == []
        assert outcome.pr_action == EMPTY_DELTA_PR_SKIP
        assert outcome.pr_url == ""

    def test_the_push_still_lands_when_the_pr_is_skipped(self, repo: Path) -> None:
        """The checkpoint is the point: a withheld pull request must never strand the work."""
        _branch_work_lands_on_main_then_merges_back(repo)

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert outcome.ok, outcome.findings
        assert outcome.pushed
        remote_heads = run_checked(["git", "ls-remote", "--heads", "origin", "feature"], cwd=repo).stdout
        assert "refs/heads/feature" in remote_heads

    def test_a_branch_carrying_real_content_still_gets_a_pr(self, repo: Path) -> None:
        """The paired positive — a guard that refused everything would pass its own negative test."""
        (repo / "feature.py").write_text("x = 1\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert outcome.pr_action == "created"
        assert outcome.pr_skip_reason == ""
        assert len(forge.created) == 1

    def test_an_unreadable_probe_still_opens_the_pr(self, repo: Path) -> None:
        """Fail CLOSED: a probe that could not run never suppresses a pull request the branch owes."""
        _branch_work_lands_on_main_then_merges_back(repo)
        forge = FakeForge()
        unreadable = CommandFailedError(["git", "diff"], 128, "", "fatal: bad revision")

        with patch("teatree.core.worktree.branch_landed.git.run_strict", side_effect=unreadable):
            outcome = run_fast_push(repo, forge, message="chore: checkpoint")

        assert outcome.pr_action == "created"
        assert len(forge.created) == 1

    def test_an_existing_pr_still_gets_the_push_on_an_empty_delta(self, repo: Path) -> None:
        """The guard gates CREATION: the open pull request exists either way."""
        _branch_work_lands_on_main_then_merges_back(repo)
        forge = FakeForge(existing_pr_url="https://example.invalid/pr/7")

        outcome = run_fast_push(repo, forge, message="chore: checkpoint")

        assert outcome.pr_action == "updated"
        assert forge.created == []

    def test_the_skip_reason_names_a_remedy_and_claims_no_unproven_cause(self, repo: Path) -> None:
        """A three-dot probe proves the delta is empty, never WHY — so the refusal may not name a cause."""
        _branch_work_lands_on_main_then_merges_back(repo)

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert "t3 fast-push" in outcome.pr_skip_reason
        assert "commit it on 'feature'" in outcome.pr_skip_reason
        assert "squash-merge" not in outcome.pr_skip_reason


class TestThePushedBranchNameIsScanned:
    """``git push --no-verify`` skips the pre-push hook that scans the ref NAME.

    The name is published the moment the push lands and survives branch deletion
    in ``refs/pull/*``, so this lane has to scan it itself or it becomes the way
    around the hook's ref-name gate. Every case passes an explicit clean message:
    the auto-generated one embeds the branch name, so a refusal under
    ``<commit-message>`` would prove nothing about the NAME being scanned.
    """

    def test_refuses_a_credential_in_the_branch_name(self, repo: Path) -> None:
        run_checked(["git", "checkout", "-b", "feat/ghp_forbiddenbrand01-onboarding"], cwd=repo)
        _commit(repo, "notes.md", "clean\n", "chore: clean")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert not outcome.ok
        assert any(
            f.gate == "secret-scan" and f.path == "<ref-name>" and f.detail.startswith("api_key")
            for f in outcome.findings
        ), outcome.findings
        assert not outcome.pushed
        assert outcome.executed_gates == LEAK_GATES

    def test_a_clean_branch_name_is_not_a_finding(self, repo: Path) -> None:
        _commit(repo, "notes.md", "clean\n", "chore: clean")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert outcome.ok, outcome.findings
        assert not any(f.path == "<ref-name>" for f in outcome.findings)

    def test_a_secret_shaped_branch_name_is_refused_by_the_secret_scan(self, repo: Path) -> None:
        """The hook runs the whole privacy scanner over the name, so this lane must too."""
        planted = "ghp" + "_" + "a1b2c3d4e5f6a7b8c9d0"
        run_checked(["git", "checkout", "-b", f"wip/{planted}"], cwd=repo)
        _commit(repo, "notes.md", "clean\n", "chore: clean")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert not outcome.ok
        assert any(f.gate == "secret-scan" and f.path == "<ref-name>" for f in outcome.findings), outcome.findings


class TestThePublishedRefIsTheScannedRef:
    """The ref-name gate scans the CURRENT BRANCH; the push must publish that same name.

    ``git push -u origin <branch>`` resolves its destination through git config, so
    two settings let a name the gate never saw reach the remote: a
    ``remote.origin.push`` refspec remaps the destination, and ``push.followTags``
    publishes tags alongside it. Both defeat only this ``--no-verify`` lane — git
    hands the pre-push hook the real destination ref — which is the lane the
    ref-name scan exists to close. Each setting is pinned on its own so one cannot
    regress behind the other.
    """

    def _remote_refs(self, repo: Path) -> str:
        return run_checked(["git", "ls-remote", "origin"], cwd=repo).stdout

    def test_a_remapped_push_refspec_cannot_publish_an_unscanned_name(self, repo: Path) -> None:
        run_checked(
            ["git", "config", "remote.origin.push", "refs/heads/feature:refs/heads/ghp_forbiddenbrand01-dest"],
            cwd=repo,
        )
        _commit(repo, "notes.md", "clean\n", "chore: clean")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert outcome.ok, outcome.findings
        assert outcome.pushed
        refs = self._remote_refs(repo)
        assert "refs/heads/feature" in refs, refs
        assert "ghp_forbiddenbrand01-dest" not in refs, f"an unscanned ref name was published: {refs}"

    def test_follow_tags_cannot_publish_an_unscanned_tag_name(self, repo: Path) -> None:
        run_checked(["git", "config", "push.followTags", "true"], cwd=repo)
        _commit(repo, "notes.md", "clean\n", "chore: clean")
        run_checked(["git", "tag", "-a", "ghp_forbiddenbrand01-tag", "-m", "tag"], cwd=repo)

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert outcome.ok, outcome.findings
        assert outcome.pushed
        refs = self._remote_refs(repo)
        assert "refs/heads/feature" in refs, refs
        assert "refs/tags/" not in refs, f"an unscanned tag name was published: {refs}"


class TestASyntheticPathNameDoesNotDisplaceARealFile:
    """The gates key findings by path, and the synthetic paths are ordinary dict keys.

    ``<ref-name>`` and ``<commit-message>`` are legal filenames, so a repo holding
    one collides with the synthetic entry: both sets of lines are kept, so the real
    file's lines reach every gate.
    """

    def test_a_real_file_named_ref_name_is_still_scanned(self, repo: Path) -> None:
        _commit(repo, "<ref-name>", "ghp_forbiddenbrand01\n", "chore: add file")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert not outcome.ok
        assert any(
            f.gate == "secret-scan" and f.path == "<ref-name>" and f.detail.startswith("api_key")
            for f in outcome.findings
        ), outcome.findings
        assert not outcome.pushed

    def test_a_real_file_named_commit_message_is_still_scanned(self, repo: Path) -> None:
        _commit(repo, "<commit-message>", "ghp_forbiddenbrand01\n", "chore: add file")

        outcome = run_fast_push(repo, FakeForge(), message="chore: checkpoint")

        assert not outcome.ok
        assert any(
            f.gate == "secret-scan" and f.path == "<commit-message>" and f.detail.startswith("api_key")
            for f in outcome.findings
        ), outcome.findings
        assert not outcome.pushed


OWNER_TOKEN = "owner-token"
BOT_TOKEN = "bot-token"
FACTORY_REMOTE = "git@gitlab.com:org/group/factory.git"
PLAIN_REMOTE = "git@gitlab.com:org/product.git"
MR_URL = "https://gitlab.com/org/group/factory/-/merge_requests/9"


class _DeclaresABot(OverlayConfig):
    """An overlay routing the factory remote — and only it — to a bot credential that may not resolve."""

    def __init__(self, *, bot: str = BOT_TOKEN) -> None:
        super().__init__()
        self._bot = bot

    def get_gitlab_token(self) -> str:
        return OWNER_TOKEN

    def get_gitlab_token_for_remote(self, remote: str) -> str:
        return self._bot if "group/factory" in remote else OWNER_TOKEN


class _Glab:
    """Stands in for ``glab``: answers who a token authenticates as, records every call's argv and token.

    The login follows the token the call runs under, so a read-back made under a different token
    than the create's reads as a different identity. Anything that is not ``glab`` (the ``git``
    steps of a whole fast-push) runs for real.
    """

    def __init__(self, logins: dict[str, str] | None = None) -> None:
        self._logins = logins or {BOT_TOKEN: "the-bot", OWNER_TOKEN: "the-owner"}
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if cmd[0] != "glab":
            return run_checked(cmd, **kwargs)
        token = kwargs["env"]["GITLAB_TOKEN"]
        self.calls.append((cmd, token))
        if cmd[:3] == ["glab", "api", "user"]:
            return CompletedProcess(cmd, 0, json.dumps({"username": self._logins[token]}), "")
        if cmd[:2] == ["glab", "api"]:
            project = unquote(cmd[2].removeprefix("projects/"))
            return CompletedProcess(cmd, 0, json.dumps({"path_with_namespace": project}), "")
        return CompletedProcess(cmd, 0, f"created {MR_URL}\n", "")

    def tokens_that(self, *verb: str) -> list[str]:
        return [token for cmd, token in self.calls if cmd[: len(verb)] == list(verb)]


class TestGlabForgeAuthorsUnderTheRepoCredential:
    """An MR on a bot-authored repo is opened as the bot, or not at all.

    ``glab mr create`` runs under whatever ``GITLAB_TOKEN`` the caller sets, so the identity
    was the overlay-wide OWNER slot for every repo: ``t3 fast-push`` and the sub-agent barrier
    of ``t3 handover create`` opened MRs the owner's account could then never approve.
    """

    @pytest.fixture(autouse=True)
    def _owner_token_and_approvers(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        def owner(_repo: str, *, credential: str) -> ForgeTokenResolution:
            return ForgeTokenResolution(credential, "test", ForgeTokenState.TOKEN, token=OWNER_TOKEN)

        monkeypatch.setattr("teatree.core.push.fast_push.resolve_repo_token", owner)
        monkeypatch.setattr("teatree.core.authoring_credential.approver_identities", lambda: frozenset({"the-owner"}))
        self._monkeypatch = monkeypatch
        reset_authoring_credential_cache()
        yield
        reset_authoring_credential_cache()

    def _forge(self, repo: Path, remote: str, *configs: OverlayConfig) -> GlabForge:
        bare = run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip()
        run_checked(["git", "remote", "set-url", "origin", remote], cwd=repo)
        run_checked(["git", "remote", "set-url", "--push", "origin", bare], cwd=repo)
        overlays = {}
        for index, config in enumerate(configs):
            overlays[f"overlay-{index}"] = MagicMock(spec=OverlayBase, config=config)
        self._monkeypatch.setattr("teatree.core.authoring_credential.get_all_overlays", lambda: overlays)
        return GlabForge(repo)

    def _whole_fast_push(self, repo: Path, forge: GlabForge, glab: _Glab) -> FastPushOutcome:
        (repo / "feature.py").write_text("x = 1\n")
        with (
            patch("teatree.core.push.fast_push.run_checked", glab),
            patch("teatree.core.push.fast_push.probe_open_pr", return_value=PrProbe.none()),
        ):
            return FastPusher(repo=repo, forge=forge, message="feat: clean change").run()

    def test_the_create_runs_under_the_bot_token_not_the_owners(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot())
        glab = _Glab()

        with patch("teatree.core.push.fast_push.run_checked", glab):
            assert forge.create_pr(branch="b", title="t", body="d") == MR_URL

        assert glab.tokens_that("glab", "mr", "create") == [BOT_TOKEN]

    def test_the_identity_read_back_runs_under_the_token_that_creates(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot())
        glab = _Glab()

        with patch("teatree.core.push.fast_push.run_checked", glab):
            forge.create_pr(branch="b", title="t", body="d")

        assert glab.tokens_that("glab", "api", "user") == glab.tokens_that("glab", "mr", "create") == [BOT_TOKEN]

    def test_an_unreachable_bot_refuses_by_name_and_creates_nothing(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot(bot=""))
        glab = _Glab()

        with patch("teatree.core.push.fast_push.run_checked", glab), pytest.raises(UnapprovableAuthorError) as refusal:
            forge.create_pr(branch="b", title="t", body="d")

        assert run_checked(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip() in str(refusal.value)
        assert glab.calls == []

    def test_a_bot_slot_that_authenticates_as_an_approver_is_refused_before_the_create(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot())
        glab = _Glab({BOT_TOKEN: "the-owner"})

        with patch("teatree.core.push.fast_push.run_checked", glab), pytest.raises(UnapprovableAuthorError) as refusal:
            forge.create_pr(branch="b", title="t", body="d")

        assert "the-owner" in str(refusal.value)
        assert glab.tokens_that("glab", "mr", "create") == []

    def test_an_ordinary_repo_keeps_the_owner_token_and_is_never_read_back(self, repo: Path) -> None:
        forge = self._forge(repo, PLAIN_REMOTE, _DeclaresABot(bot=""))
        glab = _Glab()

        with patch("teatree.core.push.fast_push.run_checked", glab):
            assert forge.create_pr(branch="b", title="t", body="d") == MR_URL

        assert glab.tokens_that("glab", "mr", "create") == [OWNER_TOKEN]
        assert glab.tokens_that("glab", "api", "user") == []

    @pytest.mark.usefixtures("clean_guard_rails")
    def test_a_whole_fast_push_pushes_and_opens_no_mr_when_the_bot_is_unreachable(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot(bot=""))
        glab = _Glab()

        outcome = self._whole_fast_push(repo, forge, glab)

        assert outcome.pushed
        assert outcome.pr_action == PR_TEXT_PR_REFUSAL
        assert "fetch and push addresses name different repositories" in outcome.pr_skip_reason
        assert glab.calls == []

    @pytest.mark.usefixtures("clean_guard_rails")
    def test_a_push_to_a_different_destination_withholds_the_merge_request(self, repo: Path) -> None:
        forge = self._forge(repo, FACTORY_REMOTE, _DeclaresABot(), _DeclaresABot(bot="other-bot-token"))
        glab = _Glab()

        outcome = self._whole_fast_push(repo, forge, glab)

        assert outcome.pushed
        assert outcome.pr_action == PR_TEXT_PR_REFUSAL
        assert "fetch and push addresses name different repositories" in outcome.pr_skip_reason
        assert glab.calls == []


class TestAMergeRequestRefusedOnItsAuthorKeepsThePushLanded:
    """Like the empty-delta skip, a withheld MR must never strand the work it was checkpointing."""

    def _refused(self, repo: Path) -> FastPushOutcome:
        class RefusingForge(FakeForge):
            def create_pr(self, *, branch: str, title: str, body: str) -> str:
                msg = f"{FACTORY_REMOTE} would be authored by the owner"
                raise UnapprovableAuthorError(msg)

        (repo / "feature.py").write_text("x = 1\n")
        return run_fast_push(repo, RefusingForge(), message="feat: clean change")

    def test_the_outcome_names_the_refusal_and_carries_no_url(self, repo: Path) -> None:
        outcome = self._refused(repo)

        assert outcome.pr_action == UNAPPROVABLE_AUTHOR_PR_REFUSAL
        assert FACTORY_REMOTE in outcome.pr_skip_reason
        assert outcome.pr_url == ""

    def test_the_push_still_lands(self, repo: Path) -> None:
        outcome = self._refused(repo)

        assert outcome.ok
        assert outcome.pushed
        assert (
            "refs/heads/feature" in run_checked(["git", "ls-remote", "--heads", "origin", "feature"], cwd=repo).stdout
        )

    def test_an_existing_mr_still_gets_the_push(self, repo: Path) -> None:
        forge = FakeForge(existing_pr_url=MR_URL)
        (repo / "feature.py").write_text("x = 1\n")

        outcome = run_fast_push(repo, forge, message="feat: clean change")

        assert outcome.pr_action == "updated"
        assert forge.created == []


@pytest.mark.parametrize("refusal", [ForgeWriteRefusedError, ForgeWriterRefusedError])
def test_a_refusal_at_the_sending_boundary_reports_the_landed_push(
    repo: Path, refusal: type[ForgeWriteRefusedError | ForgeWriterRefusedError]
) -> None:
    class RefusedAtSend(FakeForge):
        def create_pr(self, *, branch: str, title: str, body: str) -> str:
            assert run_checked(["git", "ls-remote", "--heads", "origin", branch], cwd=repo).stdout
            msg = "the destination was closed before sending"
            raise refusal(msg)

    (repo / "feature.py").write_text("x = 1\n")
    outcome = run_fast_push(repo, RefusedAtSend(), message="feat: clean change")
    assert outcome.ok
    assert outcome.pushed
    assert outcome.pr_action == "refused-project"
    assert outcome.pr_skip_reason == "the destination was closed before sending"
    assert outcome.pr_url == ""


@pytest.mark.parametrize(
    "answer", [{"body": {}}, {"status": "201", "body": {}}, {"status": 0, "body": {}}, {"status": 201}]
)
def test_a_malformed_writer_acknowledgment_leaves_pr_creation_unconfirmed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, object]
) -> None:
    socket = tmp_path / "writer.sock"
    socket.touch()
    requests: list[httpx.Request] = []

    def acknowledge(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=answer)

    class WriterForge(FakeForge):
        def create_pr(self, *, branch: str, title: str, body: str) -> str:
            payload = {"source_branch": branch, "target_branch": "main", "title": title, "description": body}
            response = ForgeWriterRelay(str(socket)).send("POST", "projects/1001/merge_requests", payload)
            return response.json()["web_url"]

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *, uds: httpx.MockTransport(acknowledge))
    (repo / "feature.py").write_text("x = 1\n")

    with pytest.raises(ForgeWriterNoAnswerError):
        run_fast_push(repo, WriterForge(), message="feat: clean change")

    (sent,) = requests
    assert (sent.method, sent.url.path) == ("POST", "/v1/write")
    assert run_checked(["git", "ls-remote", "--heads", "origin", "feature"], cwd=repo).stdout


class TestAPullRequestThatShrinksAGuardRailIsNotOpened:
    CORPUS = "tests/teatree_hooks/gate_bypass_refusals.yaml"
    KILL = "  - {id: kill-switch, command: 't3 teatree gate skill-loading disable'}\n"
    PUSH = "  - {id: force-push, command: 'git push -f origin main'}\n"

    def _branch_that_writes(self, repo: Path, corpus: str) -> None:
        run_checked(["git", "checkout", "main"], cwd=repo)
        (repo / self.CORPUS).parent.mkdir(parents=True)
        (repo / self.CORPUS).write_text(f"refuse:\n{self.KILL}{self.PUSH}allow:\n  - 'ls'\n")
        run_checked(["git", "add", "-A"], cwd=repo)
        run_checked(["git", "commit", "-m", "guard rails"], cwd=repo)
        run_checked(["git", "push", "origin", "main"], cwd=repo)
        run_checked(["git", "checkout", "-B", "feature"], cwd=repo)
        (repo / self.CORPUS).write_text(corpus)

    def test_dropping_a_refusal_pattern_pushes_but_opens_no_pull_request(self, repo: Path) -> None:
        self._branch_that_writes(repo, f"refuse:\n{self.KILL}allow:\n  - 'ls'\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="chore: tidy the corpus")

        assert forge.created == []
        assert outcome.pushed
        assert outcome.pr_action == GUARD_RAIL_SHRINK_PR_REFUSAL
        assert "refusal:force-push: 1 -> 0" in outcome.pr_refusal

    def test_adding_a_refusal_pattern_opens_the_pull_request(self, repo: Path) -> None:
        extra = "  - {id: more, command: 'x'}\n"
        self._branch_that_writes(repo, f"refuse:\n{self.KILL}{self.PUSH}{extra}allow:\n  - 'ls'\n")
        forge = FakeForge()

        outcome = run_fast_push(repo, forge, message="chore: strengthen the corpus")

        assert outcome.pr_action == "created"
        assert len(forge.created) == 1


class TestAnOpaqueIdIsRefused:
    def test_a_real_shaped_channel_id_in_a_pushed_file_is_refused(self, repo: Path) -> None:
        (repo / "notes.md").write_text("post to C0ZX91QWERT\n")

        outcome = run_fast_push(repo, FakeForge(), message="docs: channel")

        assert not outcome.ok
        assert any(f.gate == "secret-scan" and f.detail.startswith("opaque_id") for f in outcome.findings), (
            outcome.findings
        )
        assert not outcome.pushed


class TestAProvenPrivateRemoteIsNotScannedForPersonalOrHostShapes:
    """Email, home-path, IP and host-name shapes are a public-destination check; a credential is refused everywhere."""

    _ADDRESS = "maria.keller" + "@" + "shop-sample.io"

    def test_an_address_pushed_to_a_private_remote_lands(self, repo: Path) -> None:
        (repo / "notes.md").write_text(f"contact {self._ADDRESS}\n")

        with patch.object(fast_push_module, "remote_is_proven_private", return_value=True):
            outcome = run_fast_push(repo, FakeForge(), message="docs: contact")

        assert outcome.ok, outcome.findings
        assert outcome.pushed

    def test_the_same_address_to_a_remote_not_proven_private_is_refused(self, repo: Path) -> None:
        (repo / "notes.md").write_text(f"contact {self._ADDRESS}\n")

        outcome = run_fast_push(repo, FakeForge(), message="docs: contact")

        assert not outcome.ok
        assert any(f.gate == "secret-scan" and f.detail.startswith("email") for f in outcome.findings)
        assert not outcome.pushed

    def test_a_credential_to_a_private_remote_is_still_refused(self, repo: Path) -> None:
        planted = "ghp" + "_" + "a1b2c3d4e5f6a7b8c9d0"
        (repo / "config.py").write_text(f'TOKEN = "{planted}"\n')

        with patch.object(fast_push_module, "remote_is_proven_private", return_value=True):
            outcome = run_fast_push(repo, FakeForge(), message="chore: config")

        assert not outcome.ok
        assert any(f.gate == "secret-scan" and f.detail.startswith("api_key") for f in outcome.findings)
        assert not outcome.pushed


class TestTheRemoteVerdictComesFromTheDestinationResolver:
    def test_a_remote_the_resolver_proves_private_is_private(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[tuple[str, str]] = []
        monkeypatch.setattr(
            privacy_gate, "target_is_public", lambda target, forge: asked.append((target, forge)) or False
        )

        assert fast_push_module.remote_is_proven_private("git@gitlab.com:acme/widgets.git") is True
        assert asked == [("gitlab.com/acme/widgets", "gitlab")]

    def test_a_remote_the_resolver_cannot_prove_private_is_not(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(privacy_gate, "target_is_public", lambda _target, _forge: True)

        assert fast_push_module.remote_is_proven_private("git@gitlab.com:acme/widgets.git") is False

    def test_a_local_path_remote_is_not_private(self, repo: Path) -> None:
        assert fast_push_module.remote_is_proven_private(str(repo)) is False
