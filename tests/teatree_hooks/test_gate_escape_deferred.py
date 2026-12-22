import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import gate_escape_deferred as deferred

_ARGV = ["/usr/local/bin/t3", "tool", "gate-escape"]
_REFUSED = '{"allowed": false, "reason": "This gate does not accept agent escapes"}'
_UNAVAILABLE = '{"allowed": false, "reason": "Gate escape audit unavailable"}'
_ALREADY_USED = '{"allowed": false, "reason": "Gate escape was already used for this action"}'


def _spooled(tmp_path: Path) -> Path:
    path = tmp_path / "digest-call-1.json"
    path.write_text(json.dumps({"gate": "unapprovable_author_create"}), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("answer", "deleted", "tries"),
    [
        pytest.param({"return_value": subprocess.CompletedProcess([], 0, '{"allowed": true}', "")}, True, 1, id="ok"),
        pytest.param({"return_value": subprocess.CompletedProcess([], 1, _ALREADY_USED, "")}, True, 1, id="used"),
        pytest.param({"return_value": subprocess.CompletedProcess([], 69, "", "refused")}, False, 3, id="venue"),
        pytest.param({"side_effect": subprocess.TimeoutExpired([], 120)}, False, 3, id="timeout"),
        pytest.param({"return_value": subprocess.CompletedProcess([], 1, _UNAVAILABLE, "")}, False, 3, id="audit_down"),
    ],
)
def test_replay_deletes_spool_on_recorded_or_already_used(
    answer: dict, tries: int, tmp_path: Path, *, deleted: bool
) -> None:
    path = _spooled(tmp_path)
    with patch.object(deferred, "t3_argv", return_value=_ARGV), patch.object(deferred, "run_t3", **answer) as run:
        deferred.replay(path)
    assert path.exists() is not deleted
    assert run.call_count == tries
    assert run.call_args.kwargs == {"timeout": 120, "stdin_text": '{"gate": "unapprovable_author_create"}'}


def test_replay_moves_a_refused_request_aside_and_records_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
    deferred.spool_dir().mkdir(parents=True)
    path = _spooled(deferred.spool_dir())
    refused = subprocess.CompletedProcess([], 1, _REFUSED, "")
    with (
        patch.object(deferred, "t3_argv", return_value=_ARGV),
        patch.object(deferred, "run_t3", return_value=refused) as run,
    ):
        deferred.replay(path)
    run.assert_called_once()
    assert not path.exists()
    assert [moved.name for moved in deferred.failed_dir().glob("*.json")] == [path.name]
    (ledger,) = (tmp_path / "otel").glob("gate-*.jsonl")
    (row,) = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert (row["gate"], row["decision"]) == ("unapprovable_author_create", "deny")


def _live_session_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["gate_escape_deferred.py"])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "worker"})))
    monkeypatch.setenv("CLAUDE_AGENT_SDK_VERSION", "0.1.0")


def test_session_start_counts_the_refused_deferred_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
    deferred.failed_dir().mkdir(parents=True)
    for name in ("a-1.json", "b-2.json"):
        (deferred.failed_dir() / name).write_text("{}", encoding="utf-8")
    _live_session_start(monkeypatch)
    deferred.main()
    notice = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "\n" not in notice
    assert notice.startswith("2 deferred gate escapes")
    assert str(deferred.failed_dir()) in notice


def test_a_request_for_a_removed_gate_is_dropped_without_an_audit(tmp_path: Path) -> None:
    path = tmp_path / "digest-call-2.json"
    path.write_text(json.dumps({"gate": "headless_authoring"}), encoding="utf-8")
    with patch.object(deferred, "t3_argv", return_value=_ARGV), patch.object(deferred, "run_t3") as run:
        deferred.replay(path)
    assert not path.exists()
    run.assert_not_called()


def test_replay_keeps_the_spool_when_t3_is_missing(tmp_path: Path) -> None:
    path = _spooled(tmp_path)
    with patch.object(deferred, "t3_argv", return_value=None):
        deferred.replay(path)
    assert path.exists()


def test_session_start_respawns_every_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
    deferred.spool_dir().mkdir(parents=True)
    leftovers = [deferred.spool_dir() / name for name in ("a-1.json", "b-2.json")]
    for path in leftovers:
        path.write_text("{}", encoding="utf-8")
    _live_session_start(monkeypatch)
    with patch.object(deferred.subprocess, "Popen") as popen:
        deferred.main()
    assert [call.args[0][-1] for call in popen.call_args_list] == [str(path) for path in leftovers]
    assert all(call.kwargs["start_new_session"] for call in popen.call_args_list)
    assert capsys.readouterr().out == ""


def test_one_argument_replays_that_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _spooled(tmp_path)
    monkeypatch.setattr("sys.argv", ["gate_escape_deferred.py", str(path)])
    with patch.object(deferred, "replay") as replay:
        deferred.main()
    replay.assert_called_once_with(path)
