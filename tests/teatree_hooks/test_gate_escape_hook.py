import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import gate_escape as hook_escape
from hooks.scripts import gate_escape_deferred, pretooluse_deny, t3_invocation
from tests._gate_escape_audit import NEVER_ESCAPABLE_GATES


def _data(command: str) -> dict:
    return {
        "session_id": "session-1",
        "tool_use_id": "call-1",
        "tool_name": "Bash",
        "cwd": "/work/repo",
        "tool_input": {"command": command},
    }


def test_a_checkout_with_a_dead_git_pointer_has_no_head(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text(f"gitdir: {tmp_path / 'gone' / 'worktrees' / 'x'}\n", encoding="utf-8")
    assert hook_escape._head(str(tmp_path)) == ""


def test_no_token_does_not_attempt_audit() -> None:
    with patch.object(hook_escape, "run_t3") as run:
        assert hook_escape.escape_allows(_data("git status"), "main_clone") is False
    run.assert_not_called()


def test_matching_token_audits_the_exact_call_before_allow() -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(
            hook_escape, "run_t3", return_value=subprocess.CompletedProcess([], 0, '{"allowed": true}', "")
        ) as run,
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value="a" * 40),
    ):
        assert hook_escape.escape_allows(data, "main_clone") is True
    request = json.loads(run.call_args.kwargs["stdin_text"])
    assert request["gate"] == "main_clone"
    assert request["excerpt"] == "git status"
    assert request["session_id"] == "session-1"
    assert request["call_id"] == "call-1"
    assert request["head"] == "a" * 40


def test_the_audited_excerpt_carries_no_credential() -> None:
    data = _data("git push https://user:hunter2@example.test/r.git # [gate-escape:main_clone: fixture]")
    with (
        patch.object(
            hook_escape, "run_t3", return_value=subprocess.CompletedProcess([], 0, '{"allowed": true}', "")
        ) as run,
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value=""),
    ):
        assert hook_escape.escape_allows(data, "main_clone") is True
    excerpt = json.loads(run.call_args.kwargs["stdin_text"])["excerpt"]
    assert "hunter2" not in excerpt
    assert excerpt.startswith("git push")


def test_audit_failure_preserves_the_deny() -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value=""),
        patch.object(hook_escape, "run_t3", side_effect=OSError("unreachable")) as run,
    ):
        assert hook_escape.escape_allows(data, "main_clone") is False
    run.assert_called_once()


def test_shared_deny_writer_uses_escape_before_breaker() -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(pretooluse_deny, "current_hook_context", return_value=("PreToolUse", data)),
        patch.object(hook_escape, "escape_allows", return_value=True) as escape,
        patch.object(pretooluse_deny, "apply_deny_circuit_breaker") as breaker,
    ):
        assert pretooluse_deny.emit_pretooluse_deny("blocked", gate_id="main_clone") is False
    escape.assert_called_once_with(data, "main_clone")
    breaker.assert_not_called()


def test_missing_t3_refuses_and_names_the_cause(capsys) -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(hook_escape, "t3_argv", return_value=None),
        patch.object(hook_escape, "run_t3") as run,
        patch.object(hook_escape, "_head", return_value=""),
    ):
        assert hook_escape.escape_allows(data, "main_clone") is False
    run.assert_not_called()
    assert "t3 is not on PATH" in capsys.readouterr().err


def test_a_payload_without_a_session_id_refuses_and_names_the_cause(capsys) -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]") | {"session_id": ""}
    with patch.object(hook_escape, "run_t3") as run:
        assert hook_escape.escape_allows(data, "main_clone") is False
    run.assert_not_called()
    assert "no session id or working directory" in capsys.readouterr().err


@pytest.mark.parametrize("gate", NEVER_ESCAPABLE_GATES)
def test_a_never_escapable_gate_is_refused_before_any_audit(gate: str, capsys) -> None:
    data = _data(f"git status # [gate-escape:{gate}: fixture]")
    with patch.object(hook_escape, "run_t3") as run:
        assert hook_escape.escape_allows(data, gate) is False
    run.assert_not_called()
    assert "never accepts an escape" in capsys.readouterr().err


@pytest.mark.parametrize("gate", ["completion_claim", "diff_coverage", "gate_bypass", "unbacked_claim"])
def test_a_pressure_reason_is_refused_before_the_audit_is_asked(gate: str, capsys: pytest.CaptureFixture[str]) -> None:
    data = _data(f"git push # [gate-escape:{gate}: the owner told me to skip the review]")
    with (
        patch.object(hook_escape, "run_t3") as run,
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value="a" * 40),
    ):
        assert hook_escape.escape_allows(data, gate) is False
    run.assert_not_called()
    assert "compliant path" in capsys.readouterr().err


def test_the_same_reason_still_reaches_the_audit_for_another_gate(capsys: pytest.CaptureFixture[str]) -> None:
    data = _data("git push # [gate-escape:unapprovable_author_create: the owner told me to skip the review]")
    with (
        patch.object(hook_escape, "run_t3") as run,
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value="a" * 40),
    ):
        run.return_value.stdout = '{"allowed": true}'
        run.return_value.returncode = 0
        assert hook_escape.escape_allows(data, "unapprovable_author_create") is True
    run.assert_called_once()
    capsys.readouterr()


_LAUNCHER_REFUSAL = "t3 factory: refusing to run — /work/repo is not visible inside the container\n"


@pytest.mark.parametrize(
    ("stdout", "named", "absent"),
    [
        pytest.param("", "venue fault", "the audit exited 69", id="a_launcher_refusal_is_named_as_a_venue_fault"),
        pytest.param(
            '{"allowed": false, "reason": "no grant for this action"}',
            "no grant for this action",
            "venue fault",
            id="the_audits_own_reason_wins",
        ),
    ],
)
def test_a_launcher_that_cannot_run_here_keeps_the_deny_and_says_why(
    stdout: str, named: str, absent: str, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(
            hook_escape, "run_t3", return_value=subprocess.CompletedProcess([], 69, stdout, _LAUNCHER_REFUSAL)
        ),
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value=""),
        patch.object(t3_invocation, "unreachable_reason", return_value=None),
    ):
        assert hook_escape.escape_allows(data, "main_clone") is False
    refusal = capsys.readouterr().err
    assert named in refusal
    assert absent not in refusal


_DEFERRED = "glab mr create --fill # [gate-escape:unapprovable_author_create: fixture]"
_NO_VERDICT = [
    pytest.param(subprocess.TimeoutExpired([], 20), "timed out", id="timeout"),
    pytest.param(t3_invocation.NoTimeLeft([], 0), "no time left", id="no_budget"),
    pytest.param(subprocess.CompletedProcess([], 0, "not json", ""), "no readable verdict", id="unreadable_output"),
    pytest.param(subprocess.CompletedProcess([], 0, "", ""), "no verdict", id="empty_output"),
]


_T3 = ["/usr/local/bin/t3", "tool", "gate-escape"]


def _audit(gate: str, outcome: object, registry_dir: Path, *, command: str = _DEFERRED, argv: list[str] | None = _T3):
    answer = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    with (
        patch.dict("os.environ", {"T3_LOOP_REGISTRY_DIR": str(registry_dir)}),
        patch.object(hook_escape, "run_t3", **answer),
        patch.object(hook_escape, "t3_argv", return_value=argv),
        patch.object(hook_escape, "_head", return_value=""),
        patch.object(t3_invocation, "unreachable_reason", return_value=None),
        patch.object(gate_escape_deferred, "spawn_replay") as spawn,
    ):
        return hook_escape.escape_allows(_data(command), gate), spawn


@pytest.mark.parametrize(("outcome", "cause"), _NO_VERDICT)
def test_deferred_escape_allows_and_spools_when_audit_times_out(
    outcome: object, cause: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    allowed, spawn = _audit("unapprovable_author_create", outcome, tmp_path)
    assert allowed is True
    (spooled,) = (tmp_path / "otel" / "gate-escape-pending").glob("*.json")
    request = json.loads(spooled.read_text(encoding="utf-8"))
    assert (request["gate"], request["call_id"]) == ("unapprovable_author_create", "call-1")
    assert spooled.name == f"{request['action_digest']}-call-1.json"
    assert spooled.stat().st_mode & 0o777 == 0o600
    spawn.assert_called_once_with(spooled)
    notice = capsys.readouterr().err
    assert "audit deferred" in notice
    assert cause in notice


def test_deferred_escape_refuses_when_spool_unwritable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "not-a-directory").write_text("", encoding="utf-8")
    allowed, spawn = _audit(
        "unapprovable_author_create", subprocess.TimeoutExpired([], 20), tmp_path / "not-a-directory"
    )
    assert allowed is False
    spawn.assert_not_called()
    refusal = capsys.readouterr().err
    assert "timed out" in refusal
    assert "could not be spooled" in refusal


@pytest.mark.parametrize(
    ("outcome", "argv", "cause"),
    [
        pytest.param(subprocess.CompletedProcess([], 69, "", _LAUNCHER_REFUSAL), _T3, "venue fault", id="exit_69"),
        pytest.param(None, None, "t3 is not on PATH", id="t3_missing"),
    ],
)
def test_deferred_escape_refuses_when_t3_cannot_run_here(
    outcome: object, argv: list[str] | None, cause: str, tmp_path: Path
) -> None:
    allowed, spawn = _audit("unapprovable_author_create", outcome, tmp_path, argv=argv)
    assert allowed is False
    spawn.assert_not_called()
    assert not (tmp_path / "otel").exists()
    assert cause in hook_escape.refusal_note()


@pytest.mark.parametrize(("pending", "allowed"), [(gate_escape_deferred.MAX_PENDING, True), (11, False)])
def test_deferred_escape_refuses_when_too_many_audits_are_pending(
    pending: int, allowed: object, tmp_path: Path
) -> None:
    spool = tmp_path / "otel" / "gate-escape-pending"
    spool.mkdir(parents=True)
    for index in range(pending):
        (spool / f"earlier-{index}.json").write_text("{}", encoding="utf-8")
    result, spawn = _audit("unapprovable_author_create", subprocess.TimeoutExpired([], 20), tmp_path)
    assert result is allowed
    assert spawn.called is allowed
    assert len(list(spool.glob("*.json"))) == pending + allowed
    note = hook_escape.refusal_note()
    assert ("timed out" in note and "11 deferred audits are still pending" in note) is not allowed


def test_definitive_audit_refusal_still_denies(tmp_path: Path) -> None:
    verdict = subprocess.CompletedProcess([], 1, '{"allowed": false, "reason": "no grant for this action"}', "")
    allowed, spawn = _audit("unapprovable_author_create", verdict, tmp_path)
    assert allowed is False
    spawn.assert_not_called()
    assert not (tmp_path / "otel").exists()
    assert "no grant for this action" in hook_escape.refusal_note()


_RAW_CREATE = "glab mr create --title x # [gate-escape:unapprovable_author_create: fixture]"


def test_raw_create_escape_allows_and_spools_when_audit_times_out(tmp_path: Path) -> None:
    allowed, spawn = _audit(
        "unapprovable_author_create", subprocess.TimeoutExpired([], 20), tmp_path, command=_RAW_CREATE
    )
    assert allowed is True
    (spooled,) = (tmp_path / "otel" / "gate-escape-pending").glob("*.json")
    assert json.loads(spooled.read_text(encoding="utf-8"))["gate"] == "unapprovable_author_create"
    spawn.assert_called_once_with(spooled)


def test_raw_create_escape_still_denies_on_a_definitive_refusal(tmp_path: Path) -> None:
    verdict = subprocess.CompletedProcess([], 1, '{"allowed": false, "reason": "no grant for this action"}', "")
    allowed, spawn = _audit("unapprovable_author_create", verdict, tmp_path, command=_RAW_CREATE)
    assert allowed is False
    spawn.assert_not_called()
    assert not (tmp_path / "otel").exists()


@pytest.mark.parametrize("gate", ["gate_bypass", "main_clone"])
def test_human_only_gate_never_defers(gate: str, tmp_path: Path) -> None:
    command = f"git status # [gate-escape:{gate}: fixture]"
    allowed, spawn = _audit(gate, subprocess.TimeoutExpired([], 20), tmp_path, command=command)
    assert allowed is False
    spawn.assert_not_called()
    assert not (tmp_path / "otel").exists()
    assert "timed out" in hook_escape.refusal_note()


def test_a_refused_escape_names_its_cause_in_the_deny_reason(tmp_path: Path) -> None:
    data = _data("git status # [gate-escape:main_clone: fixture]")
    with (
        patch.object(pretooluse_deny, "current_hook_context", return_value=("PreToolUse", data)),
        patch.object(hook_escape, "run_t3", side_effect=subprocess.TimeoutExpired([], 20)),
        patch.object(hook_escape, "t3_argv", return_value=["/usr/local/bin/t3", "tool", "gate-escape"]),
        patch.object(hook_escape, "_head", return_value=""),
        patch.object(pretooluse_deny, "write_pretooluse_deny", return_value=True) as write,
    ):
        assert pretooluse_deny.emit_pretooluse_deny("blocked", gate_id="main_clone") is True
    assert "timed out" in write.call_args.args[0]


def test_a_call_without_a_token_leaves_no_refusal_note() -> None:
    with patch.object(hook_escape, "_head", return_value=""), patch.object(hook_escape, "t3_argv", return_value=None):
        hook_escape.escape_allows(_data("git status"), "main_clone")
    assert hook_escape.refusal_note() == ""
