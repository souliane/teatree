# test-path: cross-cutting — tests hook_router.py (hooks/), which has no single src/teatree/ mirror.
# test-path: cross-cutting — tests hook_router.py (hooks/), which has no single src/teatree/ mirror.
"""Tests for the unknown-repo push gate in hook_router.

With a declared scope, a ``git push`` whose remote is inside it proceeds; a push to any other
repository is refused and the refusal asks the person to have the new repository allowed. With no
declared scope nothing is refused. It is
never-lockout: a per-call ``[gate-escape:unknown_repo_push: <reason>]`` token allows, and an
unresolvable working directory fails open.

Tests use a real ``git init`` repo under ``tmp_path`` with a rewritten remote so the slug resolves offline.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from hooks.scripts import unknown_repo_push_gate
from tests._control_store import ControlStore
from tests._gate_escape_audit import audited_escape
from tests._owned_scope_kit import declare_owned_scope

pytestmark = pytest.mark.django_db

FACTORY_REMOTES = [
    "git@gitlab.com:example-group/tooling/example-factory.git",
    "https://gitlab.com/example-group/example-product.git",
    "ssh://git@gitlab.com/example-group/billingapi",
]
OUTSIDE_REMOTES = [
    "git@gitlab.com:acme/tool.git",
    "git@github.com:randomuser/randomrepo.git",
    "https://gitlab.com/example-group-fork/x.git",
    "https://gitlab.com.evil/example-group/x.git",
    "git@gitlab.com:example-groupx/x.git",
]
REFUSAL_TEXT = "have the new repository allowed"


@pytest.fixture(autouse=True)
def _a_declared_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_owned_scope(monkeypatch, {"gitlab.com": ["example-group"]})


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )


def _repo_with_remote(path: Path, remote_url: str) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "remote", "add", "origin", remote_url)
    return path


def _push_event(command: str, cwd: Path | None) -> dict:
    return {
        "session_id": "sess-scope-push",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd) if cwd is not None else "",
    }


def _parse_deny(capsys: pytest.CaptureFixture[str]) -> dict | None:
    output = capsys.readouterr().out.strip()
    return json.loads(output) if output else None


class TestAllowsOverlayRepoPush:
    @pytest.mark.parametrize("remote", FACTORY_REMOTES)
    def test_push_to_a_factory_repository_is_allowed(
        self, remote: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "example", remote)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", repo)) is False
        assert _parse_deny(capsys) is None


class TestRefusesNothingWithoutADeclaredScope:
    @pytest.mark.parametrize("remote", OUTSIDE_REMOTES)
    def test_any_push_proceeds(
        self, remote: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        declare_owned_scope(monkeypatch, {})
        repo = _repo_with_remote(tmp_path / "undeclared", remote)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", repo)) is False
        assert _parse_deny(capsys) is None


class TestAllowsAPushToAPathOnThisMachine:
    @pytest.mark.parametrize("remote", ["../origin", "/srv/mirror.git", "file:///srv/mirror.git"])
    def test_a_remote_with_no_host_is_not_a_repository_outside_the_namespace(
        self, remote: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "local", remote)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", repo)) is False
        assert _parse_deny(capsys) is None


class TestRefusesEveryOtherRepositoryPush:
    @pytest.mark.parametrize("remote", OUTSIDE_REMOTES)
    def test_push_outside_the_factory_namespace_is_refused_with_the_ask(
        self, remote: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "outside", remote)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", repo)) is True
        deny = _parse_deny(capsys)
        assert deny is not None
        assert deny["permissionDecision"] == "deny"
        assert REFUSAL_TEXT in deny["permissionDecisionReason"]

    def test_the_remote_named_in_the_push_decides_not_origin(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "named", FACTORY_REMOTES[0])
        event = _push_event("git push git@github.com:randomuser/randomrepo.git HEAD", repo)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is True
        assert REFUSAL_TEXT in _parse_deny(capsys)["permissionDecisionReason"]

    @pytest.mark.parametrize(
        "command",
        [
            'git push "git@github.com:randomuser/randomrepo.git" HEAD',
            "git push 'https://github.com/randomuser/randomrepo' HEAD",
            "git --no-pager push https://github.com/randomuser/randomrepo HEAD",
            "git -p -c a.b=c push https://github.com/randomuser/randomrepo HEAD",
            "git push --repo=https://github.com/randomuser/randomrepo",
        ],
    )
    def test_the_named_remote_decides_however_the_push_is_spelled(
        self, command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "spelled", FACTORY_REMOTES[0])
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event(command, repo)) is True
        assert REFUSAL_TEXT in _parse_deny(capsys)["permissionDecisionReason"]

    def test_git_dash_c_push_is_classified_by_the_named_repo(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``git -C <dir> push`` names the repo; the ambient cwd does not."""
        session = _repo_with_remote(tmp_path / "session", FACTORY_REMOTES[0])
        elsewhere = _repo_with_remote(tmp_path / "elsewhere", OUTSIDE_REMOTES[1])
        event = _push_event(f"git -C {elsewhere} push origin main", session)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is True
        assert _parse_deny(capsys) is not None

    def test_cd_prefixed_push_is_classified_by_the_cd_target(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session = _repo_with_remote(tmp_path / "session2", FACTORY_REMOTES[0])
        elsewhere = _repo_with_remote(tmp_path / "elsewhere2", OUTSIDE_REMOTES[1])
        event = _push_event(f"cd {elsewhere} && git push origin main", session)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is True
        assert _parse_deny(capsys) is not None

    def test_dash_c_push_to_a_factory_repository_is_allowed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The other direction: the named repo is the company's even though the session sits elsewhere."""
        session = _repo_with_remote(tmp_path / "session3", OUTSIDE_REMOTES[1])
        factory_repo = _repo_with_remote(tmp_path / "elsewhere3", FACTORY_REMOTES[0])
        event = _push_event(f"git -C {factory_repo} push origin main", session)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is False
        assert _parse_deny(capsys) is None

    def test_a_push_on_its_own_line_is_classified_like_any_other(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / "newline", OUTSIDE_REMOTES[1])
        event = _push_event(f"cd {repo}\ngit push origin main", repo)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is True
        assert REFUSAL_TEXT in _parse_deny(capsys)["permissionDecisionReason"]

    def test_push_inside_a_quoted_string_is_not_a_push(self, tmp_path: Path) -> None:
        """The verb is read off the quote-stripped skeleton, as in every sibling gate."""
        repo = _repo_with_remote(tmp_path / "quoted", OUTSIDE_REMOTES[1])
        event = _push_event("git commit -m 'do not git push this yet'", repo)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is False

    def test_non_push_command_is_ignored(self, tmp_path: Path) -> None:
        repo = _repo_with_remote(tmp_path / "outside2", OUTSIDE_REMOTES[1])
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git status", repo)) is False

    def test_dry_run_push_is_ignored(self, tmp_path: Path) -> None:
        repo = _repo_with_remote(tmp_path / "outside3", OUTSIDE_REMOTES[1])
        assert (
            unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push --dry-run origin HEAD", repo))
            is False
        )

    def test_dash_c_dry_run_push_is_ignored(self, tmp_path: Path) -> None:
        repo = _repo_with_remote(tmp_path / "outside4", OUTSIDE_REMOTES[1])
        event = _push_event(f"git -C {repo} push --dry-run origin HEAD", repo)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is False


class TestTheDryRunExemptionBelongsToItsOwnPush:
    """The exemption is read off ONE push's own arguments, not the whole command.

    A whole-command search hands one push's ``--dry-run`` to every push chained
    beside it, so ``git push --dry-run x && git push y`` walks the live half
    straight past the gate — in EITHER order, and under any separator. The
    same search also exempted a real push on the strength of the words merely
    appearing in a quoted commit message or another option's value.
    """

    @pytest.mark.parametrize(
        ("case_id", "command"),
        [
            ("quoted-in-commit-message", "git commit -m 'run git push --dry-run first' && git push origin HEAD"),
            ("inside-an-option-value", "git push origin HEAD -o merge_request.title='ship the --dry-run mode'"),
            ("dry-run-leads", "git push --dry-run origin HEAD && git push origin HEAD"),
            ("dry-run-trails", "git push origin HEAD && git push --dry-run origin HEAD"),
            ("semicolon-separated", "git push -n origin HEAD ; git push origin HEAD"),
        ],
    )
    def test_a_real_push_beside_a_dry_run_mention_is_still_gated(
        self, case_id: str, command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo_with_remote(tmp_path / case_id, OUTSIDE_REMOTES[1])
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event(command, repo)) is True
        assert _parse_deny(capsys) is not None

    def test_a_dash_c_dry_run_does_not_exempt_the_dash_c_push_chained_after_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The prefix that lets `git -C <dir> push` be seen at all consumes the leading
        # separator, so the per-push segment must start at the verb, not at the match.
        repo = _repo_with_remote(tmp_path / "dash-c-chain", OUTSIDE_REMOTES[1])
        command = f"git -C {repo} push --dry-run origin HEAD && git -C {repo} push origin HEAD"
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event(command, repo)) is True
        assert _parse_deny(capsys) is not None

    @pytest.mark.parametrize("command", ["git push -n origin HEAD", "git push --dry-run"])
    def test_a_genuine_dry_run_is_still_exempt(self, command: str, tmp_path: Path) -> None:
        repo = _repo_with_remote(tmp_path / command[-6:].replace(" ", "_"), OUTSIDE_REMOTES[1])
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event(command, repo)) is False


class TestNeverLockout:
    def test_per_call_token_allows(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = _repo_with_remote(tmp_path / "tok", OUTSIDE_REMOTES[1])
        command = "git push origin HEAD # [gate-escape:unknown_repo_push: vetted one-off]"
        event = _push_event(command, repo)
        with audited_escape(event) as requests:
            assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is False
        assert _parse_deny(capsys) is None
        assert [request["gate"] for request in requests] == ["unknown_repo_push"]

    def test_a_stored_false_switch_row_does_not_disable_the_gate(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        repo = _repo_with_remote(tmp_path / "killed", OUTSIDE_REMOTES[1])
        control_store.set_settings({"unknown_repo_push_gate_enabled": False})
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", repo)) is True

    def test_unresolvable_cwd_fails_open(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(_push_event("git push origin HEAD", None)) is False
        assert _parse_deny(capsys) is None

    def test_legacy_scope_push_marker_does_not_allow(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = _repo_with_remote(tmp_path / "legacy", OUTSIDE_REMOTES[1])
        event = _push_event("git push origin HEAD # [scope-push-ok: legacy]", repo)
        assert unknown_repo_push_gate.handle_block_unknown_repo_push(event) is True
        assert _parse_deny(capsys) is not None
