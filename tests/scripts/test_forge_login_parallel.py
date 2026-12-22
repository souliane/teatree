"""Four t3 processes writing the one login at once leave a whole login behind, whatever one read of the store does."""

import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import yaml
from django.test import TestCase

TOKEN = "parallel-login-token-4d1e"
STALE = "the-login-an-earlier-run-wrote"
PROCESSES = 4

_WORKER = f"""
import os
import sys
import time
from pathlib import Path

from teatree.utils import secrets
from teatree.forge_identity.forge_auth import ForgeLogin


class StoreWhoseFirstReadFails:
    label = "a store whose first read fails"

    def read(self, key):
        try:
            os.close(os.open(os.environ["FIRST_READ_MARKER"], os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            return {TOKEN!r}
        time.sleep(float(os.environ["FIRST_READ_PAUSE"]))
        if os.environ["FIRST_READ_FAILS_BY"] == "raising":
            raise secrets.SecretStoreError("the store did not answer")
        return None


secrets.install_store(StoreWhoseFirstReadFails())
ForgeLogin(Path(sys.argv[1])).materialise()
"""


class LoginWatcher(threading.Thread):
    def __init__(self, home: Path) -> None:
        super().__init__(daemon=True)
        self.credentials = home / ".git-credentials"
        self.glab = home / ".config" / "glab-cli" / "config.yml"
        self.stopped = threading.Event()
        self.torn: set[str] = set()

    def run(self) -> None:
        while not self.stopped.is_set():
            for path in (self.credentials, self.glab):
                try:
                    if not path.read_text(encoding="utf-8"):
                        self.torn.add(f"{path.name} was empty")
                except FileNotFoundError:
                    self.torn.add(f"{path.name} was missing")
            self.stopped.wait(0.001)


class TestFourProcessesAndOneFailingRead(TestCase):
    def _home(self) -> Path:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / ".config" / "glab-cli").mkdir(parents=True)
        (home / ".git-credentials").write_text(f"https://oauth2:{STALE}@gitlab.com\n", encoding="utf-8")
        (home / ".config" / "glab-cli" / "config.yml").write_text(
            yaml.safe_dump({"hosts": {"gitlab.com": {"token": STALE, "api_protocol": "https"}}}), encoding="utf-8"
        )
        return home

    def test_every_process_finishes_and_the_login_is_never_empty_or_missing(self) -> None:
        for fails_by in ("returning nothing", "raising"):
            with self.subTest(fails_by=fails_by):
                home = self._home()
                env = os.environ | {
                    "HOME": str(home),
                    "XDG_CONFIG_HOME": str(home / ".config"),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                    "FIRST_READ_MARKER": str(home / "first-read"),
                    "FIRST_READ_PAUSE": "0.6",
                    "FIRST_READ_FAILS_BY": fails_by,
                }
                watcher = LoginWatcher(home)
                watcher.start()

                workers = [
                    subprocess.Popen(
                        [sys.executable, "-c", _WORKER, str(home)],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    for _ in range(PROCESSES)
                ]
                outcomes = [(worker.communicate(timeout=120)[1], worker.returncode) for worker in workers]
                watcher.stopped.set()
                watcher.join()

                assert [code for _, code in outcomes] == [0] * PROCESSES, outcomes
                assert watcher.torn == set()
                assert watcher.credentials.read_text(encoding="utf-8") == f"https://oauth2:{TOKEN}@gitlab.com\n"
                glab = yaml.safe_load(watcher.glab.read_text(encoding="utf-8"))
                assert glab["hosts"]["gitlab.com"]["token"] == TOKEN
