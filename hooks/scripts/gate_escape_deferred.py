"""Finish a gate-escape audit the hook could not get a verdict for inside its own budget."""

import json
import os
import re
import subprocess  # noqa: S404 — detached re-run of this script; the `t3` call itself goes through the seam
import sys
from pathlib import Path

# Run as a script, the plugin root is not on ``sys.path``; the imports below need it.
if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks.scripts.additional_context import emit_additional_context
from hooks.scripts.gate_ledger import ledger_directory, write_gate_decision
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.session_opt_in import plugin_on_for_payload
from hooks.scripts.t3_invocation import run_t3, t3_argv

_ALREADY_RECORDED = "already used for this action"
_AUDIT_DOWN = "audit unavailable"
_TRIES = 3
MAX_PENDING = 10


def spool_dir() -> Path:
    return ledger_directory() / "gate-escape-pending"


def failed_dir() -> Path:
    return ledger_directory() / "gate-escape-failed"


def spool(request: dict[str, str]) -> Path:
    directory = spool_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (pending := len(list(directory.glob("*.json")))) > MAX_PENDING:
        message = f"{pending} deferred audits are still pending"
        raise OSError(message)
    name = re.sub(r"[^\w.-]", "_", f"{request['action_digest']}-{request['call_id']}")
    path = directory / f"{name}.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump(request, handle)
    return path


def spawn_replay(path: Path) -> None:
    subprocess.Popen(  # noqa: S603 — fixed argv: this interpreter, this script, one spool path
        [sys.executable, str(Path(__file__).resolve()), str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _gate_was_removed(path: Path) -> bool:
    with teatree_src_on_path():
        from teatree.hooks.gate_escape import KNOWN_GATES

    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("gate", "")) not in KNOWN_GATES
    except (OSError, ValueError, AttributeError):
        return False


def replay(path: Path) -> None:
    if _gate_was_removed(path):
        path.unlink(missing_ok=True)
        return
    argv = t3_argv("tool", "gate-escape")
    for _ in range(_TRIES if argv else 0):
        try:
            text = path.read_text(encoding="utf-8")
            request = json.loads(text)
            verdict = json.loads(run_t3(argv, timeout=120, stdin_text=text).stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        reason = str(verdict.get("reason"))
        if verdict.get("allowed") is True or _ALREADY_RECORDED in reason:
            path.unlink(missing_ok=True)
            return
        if verdict.get("allowed") is False and _AUDIT_DOWN not in reason:
            _set_aside(path, request)
            return


def _set_aside(path: Path, request: dict[str, str]) -> None:
    failed_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    path.replace(failed_dir() / path.name)
    gate = str(request.get("gate", ""))
    write_gate_decision(gate=gate, decision="deny", rule=gate, session_id=str(request.get("session_id", "")))


def main() -> None:
    if len(sys.argv) > 1:
        replay(Path(sys.argv[1]))
        return
    if not plugin_on_for_payload(sys.stdin.read()):
        return
    for path in sorted(spool_dir().glob("*.json")):
        spawn_replay(path)
    if failed := len(list(failed_dir().glob("*.json"))):
        notice = f"{failed} deferred gate escapes were refused by the audit after the action ran; review and clear"
        emit_additional_context("SessionStart", f"{notice} {failed_dir()}.")


if __name__ == "__main__":
    main()
