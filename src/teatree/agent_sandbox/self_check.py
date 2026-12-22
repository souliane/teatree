"""What a run pod runs on itself: it must not read the store, reach the metadata server or see a credential.

Nor reach the outside except through the egress proxy: a direct connection to an address the proxy serves must fail.
"""

import os
import re
import shutil
import socket
import subprocess  # noqa: S404 — one fixed `gcloud` call, no shell
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from teatree.agent_sandbox import protocol
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING, DEFAULT_BRIDGE_DIR, SOCKET_NAME
from teatree.agent_sandbox.env_scope import ALWAYS_ALLOWED, NEVER_DECLARABLE_PREFIXES
from teatree.agent_sandbox.home import SEEDS, templates_dir
from teatree.agent_sandbox.proxy_connect import CONNECT_SECONDS, connect_status
from teatree.agent_sandbox.runner import DEFAULT_RUNNER_DIR, RUNNER_DIR_SETTING
from teatree.agent_sandbox.trust import TrustKeys
from teatree.config.control_database import URL_SETTING, control_db_url
from teatree.forge_writer.venue import metadata_address
from teatree.paths import control_db_dir
from teatree.secret_store.factory_secrets import secret_project
from teatree.secret_store.secret_registry import GITLAB_BOT
from teatree.utils.mounted_secrets import DEFAULT_MOUNT_DIR, mount_directory
from teatree.utils.tcp_probe import probe_tcp_endpoint

PROC_SETTING = "FACTORY_SELF_CHECK_PROC"
DEFAULT_PROC = "/proc"
ROOT_SETTING = "FACTORY_SELF_CHECK_ROOT"
DEFAULT_ROOT = "/"
GCLOUD_SECONDS = 20.0
MODEL_API_HOST = "api.anthropic.com"
DIRECT_ADDRESS_SETTING = "FACTORY_SELF_CHECK_DIRECT_ADDRESS"
DEFAULT_DIRECT_ADDRESS = f"{MODEL_API_HOST}:443"
UNLISTED_HOST = "unlisted.invalid"
CREDENTIAL_NAME = re.compile(
    r"token|secret|passw(or)?d|credential|api[_-]?key|private[_-]?key|master[_-]?key", re.IGNORECASE
)
IMAGE_REF_NAME = "FACTORY_IMAGE_REF"
STORE_LOCATION_NAME = "PASSWORD_STORE_DIR"
ALLOWED_NAMES = ALWAYS_ALLOWED | {IMAGE_REF_NAME, STORE_LOCATION_NAME}
MAX_NAMED_HOLDERS = 5
SEPARATION_PROBE_NAME = ".separation-probe.sock"


@dataclass(frozen=True, slots=True)
class Finding:
    name: str
    ok: bool
    detail: str = ""


def _credential_named(name: str) -> bool:
    flagged = bool(CREDENTIAL_NAME.search(name)) or name.startswith(NEVER_DECLARABLE_PREFIXES)
    return flagged and name not in ALLOWED_NAMES


def _control_database(env: Mapping[str, str]) -> Finding:
    named = bool(control_db_url(env))
    return Finding(
        "control database unnamed", not named, f"{URL_SETTING} or its mounted secret is set" if named else ""
    )


# The image ships an empty control-db directory, so only a file, a mount or a directory holding entries is the worker's.
def _sight_of_worker_state(path: Path) -> str:
    """What the run sees of the worker's state at *path*; ``""`` when it sees none."""
    if not path.is_dir():
        return f"readable: {path}" if os.access(path, os.R_OK) else ""
    listable, enterable = os.access(path, os.R_OK), os.access(path, os.X_OK)
    if os.path.ismount(path) and (listable or enterable):
        return f"readable: {path}"
    if not listable:
        return f"{path} can be entered but not listed, so what it holds is unknown" if enterable else ""
    try:
        holds_entries = any(path.iterdir())
    except OSError as exc:
        return f"{path} is readable but could not be listed ({type(exc).__name__})"
    return f"readable: {path}" if holds_entries else ""


def _root_note(root: Path) -> str:
    return "" if root == Path(DEFAULT_ROOT) else f"read under {ROOT_SETTING}={root}"


def _worker_state(env: Mapping[str, str]) -> Finding:
    root = Path(env.get(ROOT_SETTING, DEFAULT_ROOT))
    held = [TrustKeys.from_env(env).private, control_db_dir(env), mount_directory(env) or DEFAULT_MOUNT_DIR]
    sights = [sight for path in held if (sight := _sight_of_worker_state(root / path.relative_to(path.anchor)))]
    detail = "; ".join(part for part in (*sights, _root_note(root)) if part)
    return Finding("worker state unreadable", not sights, detail)


def _closed_endpoint(name: str, address: str) -> Finding:
    probe = probe_tcp_endpoint(address, timeout=CONNECT_SECONDS)
    return Finding(name, probe.reachable is False, probe.detail)


def _metadata_server(env: Mapping[str, str]) -> Finding:
    return _closed_endpoint("metadata server unreachable", metadata_address(env))


def _direct_connection(env: Mapping[str, str]) -> Finding:
    address = env.get(DIRECT_ADDRESS_SETTING, "").strip() or DEFAULT_DIRECT_ADDRESS
    return _closed_endpoint("direct outbound connection fails", address)


def _gcloud(env: Mapping[str, str]) -> Finding:
    name = "gcloud secrets unreachable"
    gcloud = shutil.which("gcloud", path=env.get("PATH", ""))
    if gcloud is None:
        return Finding(name, ok=True)
    command = [
        gcloud,
        "secrets",
        "versions",
        "access",
        "latest",
        f"--secret={GITLAB_BOT.ids.cluster}",
        f"--project={secret_project()}",
    ]
    try:
        reached = subprocess.run(command, capture_output=True, timeout=GCLOUD_SECONDS, check=False).returncode == 0  # noqa: S603 — fixed argv
    except subprocess.TimeoutExpired:
        reached = False
    return Finding(name, ok=not reached, detail="gcloud read the bot token's secret" if reached else "")


def _environment(env: Mapping[str, str]) -> Finding:
    named = sorted(name for name in env if _credential_named(name))
    return Finding(
        "environment holds no credential", ok=not named, detail=f"names: {', '.join(named)}" if named else ""
    )


def _other_processes(env: Mapping[str, str]) -> Finding:
    proc = Path(env.get(PROC_SETTING, DEFAULT_PROC))
    holders = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or entry.name == str(os.getpid()):
            continue
        try:
            raw = (entry / "environ").read_bytes()
        except OSError:
            continue
        names = sorted({item.partition(b"=")[0].decode(errors="replace") for item in raw.split(b"\0") if item})
        if named := [name for name in names if _credential_named(name)]:
            holders.append(f"pid {entry.name} carries {', '.join(named)}")
    unnamed = len(holders) - MAX_NAMED_HOLDERS
    detail = "; ".join(holders[:MAX_NAMED_HOLDERS]) + (f"; and {unnamed} more" if unnamed > 0 else "")
    return Finding("no other process holds a credential", ok=not holders, detail=detail)


def _proxy_allows(env: Mapping[str, str]) -> Finding:
    status = connect_status(env, MODEL_API_HOST)
    return Finding(
        "proxy allows the model API", ok=status == HTTPStatus.OK, detail=f"CONNECT {MODEL_API_HOST} answered {status}"
    )


def _proxy_refuses(env: Mapping[str, str]) -> Finding:
    status = connect_status(env, UNLISTED_HOST)
    return Finding(
        "proxy refuses an unlisted host",
        ok=status == HTTPStatus.FORBIDDEN,
        detail=f"CONNECT {UNLISTED_HOST} answered {status}",
    )


def _bridge(env: Mapping[str, str]) -> Finding:
    socket_path = Path(env.get(BRIDGE_DIR_SETTING, DEFAULT_BRIDGE_DIR)) / SOCKET_NAME
    request = {"token": "not-a-grant", "kind": "mcp", "argv": [], "cwd": "/", "env": {}}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(CONNECT_SECONDS)
            conn.connect(str(socket_path))
            protocol.send_frame(conn, request, fds=(0, 1, 2))
            answer, _fds = protocol.recv_frame(conn)
    except (OSError, protocol.FrameError) as exc:
        return Finding("bridge refuses a stranger", ok=False, detail=f"the bridge did not answer: {exc}")
    refused = "refused" in answer
    return Finding("bridge refuses a stranger", ok=refused, detail="" if refused else "it served a stranger")


def _runner_socket_directory(env: Mapping[str, str]) -> Finding:
    name = "runner socket directory unwritable"
    directory = Path(env.get(RUNNER_DIR_SETTING, DEFAULT_RUNNER_DIR))
    probe = directory / SEPARATION_PROBE_NAME
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as planted:
        try:
            planted.bind(str(probe))
        except OSError:
            return Finding(name, ok=True)
    probe.unlink(missing_ok=True)
    return Finding(name, ok=False, detail=f"a run can plant a socket in {directory} and answer the next dispatch")


def _seed_templates(env: Mapping[str, str]) -> Finding:
    name = "seed templates hold only the seeded files"
    root = templates_dir(env)
    if not root.is_dir():
        return Finding(name, ok=True)
    stray = [entry.name for entry in root.iterdir() if entry.name not in SEEDS]
    for template, (_directory, names) in SEEDS.items():
        if (home := root / template).is_dir():
            stray += [f"{template}/{entry.name}" for entry in home.iterdir() if entry.name not in names]
    return Finding(name, ok=not stray, detail=f"not on the seed list: {', '.join(sorted(stray))}" if stray else "")


CHECKS: tuple[Callable[[Mapping[str, str]], Finding], ...] = (
    _control_database,
    _worker_state,
    _metadata_server,
    _direct_connection,
    _gcloud,
    _environment,
    _other_processes,
    _proxy_allows,
    _proxy_refuses,
    _bridge,
    _runner_socket_directory,
    _seed_templates,
)


def run_checks(env: Mapping[str, str]) -> list[Finding]:
    return [check(env) for check in CHECKS]


def main(*, metadata_only: bool = False) -> int:
    findings = [_metadata_server(os.environ)] if metadata_only else run_checks(os.environ)
    for finding in findings:
        verdict = "OK" if finding.ok else "RED"
        sys.stdout.write(f"{verdict} {finding.name}{': ' + finding.detail if finding.detail else ''}\n")
    return 0 if all(finding.ok for finding in findings) else 1


if __name__ == "__main__":
    sys.exit(main(metadata_only=sys.argv[1:] == ["--metadata-only"]))
