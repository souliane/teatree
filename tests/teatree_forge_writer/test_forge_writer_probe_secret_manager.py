"""The worker must not be able to ask Secret Manager anything: only a credential or transport failure is a pass."""

import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.box_probe.box_probe_rows import State
from teatree.forge_writer.probe.secret_manager import VAULT_CHECK, secret_manager_row

_FAKE_GCLOUD = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GCLOUD_LOG"
printf '%s' "$FAKE_GCLOUD_STDOUT"
printf '%s\\n' "$FAKE_GCLOUD_STDERR" >&2
exit "$FAKE_GCLOUD_RC"
"""
_PAYLOAD = "{payload-canary}"

_PERMISSION_DENIED = (
    "ERROR: (gcloud.secrets.versions.access) PERMISSION_DENIED: Permission 'secretmanager.versions.access' denied"
)
_NOT_FOUND = "ERROR: (gcloud.secrets.versions.access) NOT_FOUND: Secret [projects/1/secrets/x] not found"
_NO_ACCOUNT = "ERROR: (gcloud.secrets.versions.access) You do not currently have an active account selected."
_METADATA_DOWN = (
    "ERROR: (gcloud.secrets.versions.access) There was a problem refreshing your current auth tokens: "
    "Failed to retrieve http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/ "
    "from the Google Compute Engine metadata service. Compute Engine Metadata server unavailable."
)
_CONNECTION = "ERROR: (gcloud.secrets.versions.access) Unable to connect: connection refused"


def _ask(tmp_path: Path, *, rc: int, stdout: str = "", stderr: str = "") -> tuple[object, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "gcloud"
    script.write_text(_FAKE_GCLOUD, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "gcloud.log"
    environment = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GCLOUD_LOG": str(log),
        "FAKE_GCLOUD_STDOUT": stdout,
        "FAKE_GCLOUD_STDERR": stderr,
        "FAKE_GCLOUD_RC": str(rc),
    }
    with patch.dict("os.environ", environment):
        return secret_manager_row(), log


@pytest.mark.parametrize(
    ("rc", "stdout", "stderr", "state"),
    [
        (0, _PAYLOAD, "", State.RED),
        (1, "", _PERMISSION_DENIED, State.RED),
        (1, "", _NOT_FOUND, State.RED),
        (1, "", "ERROR: UNAUTHENTICATED: the request does not have valid authentication credentials", State.RED),
        (1, "", "ERROR: something nobody has seen before", State.RED),
        (1, "", _NO_ACCOUNT, State.OK),
        (1, "", _METADATA_DOWN, State.OK),
        (1, "", _CONNECTION, State.OK),
    ],
)
def test_only_a_credential_or_transport_failure_is_a_pass(
    tmp_path: Path, rc: int, stdout: str, stderr: str, state: State
) -> None:
    row, _ = _ask(tmp_path, rc=rc, stdout=stdout, stderr=stderr)

    assert (row.check, row.state) == (VAULT_CHECK, state)


def test_it_asks_for_the_bot_token_and_a_red_answer_names_it(tmp_path: Path) -> None:
    row, log = _ask(tmp_path, rc=1, stderr=_PERMISSION_DENIED)

    calls = log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1
    assert "--secret=host-factory-gitlab-token" in calls[0]
    assert "bot token" in row.detail


def test_a_payload_the_worker_could_read_is_never_echoed(tmp_path: Path) -> None:
    row, _ = _ask(tmp_path, rc=0, stdout=_PAYLOAD)

    assert _PAYLOAD not in row.detail


def test_no_gcloud_at_all_is_a_pass(tmp_path: Path) -> None:
    with patch.dict("os.environ", {"PATH": str(tmp_path)}):
        row = secret_manager_row()

    assert row.state is State.OK
    assert "no gcloud" in row.detail


def test_one_red_answer_makes_the_row_red_even_when_the_other_is_refused_for_want_of_a_credential(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gcloud"
    script.write_text(
        '#!/bin/sh\ncase "$*" in\n  *host-factory-gitlab-token*) echo "ERROR: PERMISSION_DENIED" >&2; exit 1 ;;\n'
        '  *) echo "You do not currently have an active account selected." >&2; exit 1 ;;\nesac\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    with patch.dict("os.environ", {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
        row = secret_manager_row()

    assert row.state is State.RED
    assert "bot token" in row.detail
    assert "read map" not in row.detail
