import getpass
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from teatree.secret_writer.__main__ import main


def test_health_fails_when_no_writer_listens(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["health", "--socket", str(tmp_path / "absent.sock"), "--writer-user", getpass.getuser()])

    assert exited.value.code == 1


def test_serve_refuses_an_undeclared_caller_user(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["serve", "--socket", str(tmp_path / "writer.sock"), "--caller-user", "no-such-user-4f1c"])

    assert exited.value.code == 2


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="the deployed writer checks Linux peer credentials")
def test_the_served_writer_answers_its_health_route() -> None:
    with tempfile.TemporaryDirectory(prefix="secret-writer-serve-", dir="/tmp") as directory:
        Path(directory).chmod(0o755)
        path = Path(directory) / "writer.sock"
        environment = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
        serving = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "teatree.secret_writer",
                "serve",
                "--socket",
                str(path),
                "--caller-user",
                getpass.getuser(),
            ],
            env=environment,
        )
        try:
            deadline = time.monotonic() + 10
            while not path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            main(["health", "--socket", str(path), "--writer-user", getpass.getuser()])
        finally:
            serving.terminate()
            serving.wait(timeout=5)
