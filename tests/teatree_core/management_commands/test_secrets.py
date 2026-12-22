# test-path: cross-cutting
import io
import json
import logging
import os
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.utils.secrets import SecretStoreError, use_store
from tests.secret_memory_store import MemoryStore

CANARY = "canary-5538-ünïcode"


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class _OverlayStore(MemoryStore):
    """A store that cannot read some names and refuses to write others, as an overlay's store can."""

    def __init__(self) -> None:
        super().__init__()
        self.unreadable: set[str] = set()
        self.refused: set[str] = set()

    def read(self, key: str) -> str | None:
        if key in self.unreadable:
            message = f"{key!r} could not be read"
            raise SecretStoreError(message)
        return super().read(key)

    def write(self, key: str, value: str) -> bool:
        if key in self.refused:
            raise SecretStoreError.not_held(key)
        return super().write(key, value)


class TestSecretsCommandsKeepValuesOffEveryChannel(TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = _OverlayStore()
        self.enterContext(use_store(self.store))

    def _run(self, *args: str, stdin: str = "") -> tuple[str, str, int]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (
            self.assertLogs(level=logging.DEBUG) as logs,
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(sys, "stdin", io.StringIO(stdin)),
        ):
            logging.getLogger("probe").debug("start")
            try:
                call_command("secrets", *args)
            except SystemExit as raised:
                code = int(raised.code or 0)
        assert CANARY not in "\n".join(logs.output)
        return out.getvalue(), err.getvalue(), code

    def test_set_stores_the_value_and_prints_only_the_store_and_the_name(self) -> None:
        out, err, code = self._run("set", "team/token", stdin=f"{CANARY}\n")
        assert code == 0
        assert out.strip() == "stored team/token"
        assert CANARY not in out + err
        assert self.store.entries["team/token"] == CANARY

    def test_set_refuses_an_empty_value_and_stores_nothing(self) -> None:
        _, err, code = self._run("set", "team/token", stdin="\n")
        assert code == 1
        assert "empty" in err
        assert self.store.entries == {}

    def test_set_of_a_name_the_store_does_not_hold_is_refused_and_names_it(self) -> None:
        self.store.refused.add("team/token")
        out, err, code = self._run("set", "team/token", stdin=f"{CANARY}\n")
        assert (code, out) == (2, "")
        assert "team/token" in err
        assert CANARY not in err
        assert self.store.entries == {}

    def test_ls_lists_the_names_under_a_folder_and_no_value(self) -> None:
        self.store.entries.update({"team/token": CANARY, "team/other": CANARY, "elsewhere/token": CANARY})
        out, err, code = self._run("ls", "team")
        assert (code, out.splitlines()) == (0, ["other", "token"])
        assert CANARY not in out + err

    def test_rm_removes_the_row(self) -> None:
        self.store.entries["team/token"] = CANARY
        out, _, code = self._run("rm", "team/token")
        assert (code, out.strip()) == (0, "removed team/token")
        assert self.store.entries == {}

    def test_rm_of_an_absent_entry_exits_1(self) -> None:
        _, err, code = self._run("rm", "team/token")
        assert code == 1
        assert "team/token is not in the secret store" in err

    def test_get_through_a_pipe_returns_the_first_line_and_exit_codes_distinguish_the_failures(self) -> None:
        self.store.entries["team/token"] = f"{CANARY}\nsecond line"
        out, _, code = self._run("get", "team/token")
        assert (code, out) == (0, f"{CANARY}\n")
        assert self._run("get", "team/absent")[2] == 1
        self.store.unreadable.add("team/token")
        out, err, code = self._run("get", "team/token")
        assert code == 2
        assert CANARY not in out + err

    def test_get_refuses_when_stdout_is_a_terminal(self) -> None:
        self.store.entries["team/token"] = CANARY
        terminal = _Terminal()
        with redirect_stdout(terminal), redirect_stderr(io.StringIO()), pytest.raises(SystemExit) as raised:
            call_command("secrets", "get", "team/token")
        assert raised.value.code == 3
        assert CANARY not in terminal.getvalue()

    def test_exec_delivers_the_value_to_the_child_environment_only(self) -> None:
        self.store.entries["team/token"] = CANARY
        sink = self.root / "child-saw"
        script = (
            "import json, os, pathlib, sys; "
            f"pathlib.Path({str(sink)!r}).write_text(json.dumps([os.environ['SECRET_VALUE'], sys.argv]))"
        )
        out, err, code = self._run("exec", "--env", "SECRET_VALUE=team/token", "--", sys.executable, "-c", script)
        assert code == 0
        value, argv = json.loads(sink.read_text())
        assert value == CANARY
        assert CANARY not in " ".join(argv)
        assert CANARY not in out + err
        assert "SECRET_VALUE" not in os.environ

    def test_verify_lists_names_and_statuses_only_and_exits_one_only_on_an_unreadable_row(self) -> None:
        ConfigSetting.objects.create(scope="global", key="github_token_pass_key", value="team/github")
        ConfigSetting.objects.create(scope="global", key="gitlab_token_pass_key", value="team/absent")
        self.store.entries["team/github"] = CANARY
        out, err, code = self._run("verify")
        assert code == 0
        assert "ok\tteam/github" in out
        assert "absent\tteam/absent" in out
        assert CANARY not in out + err
        self.store.unreadable.add("team/github")
        out, err, code = self._run("verify")
        assert code == 1
        assert "unreadable\tteam/github" in out
        assert CANARY not in out + err
