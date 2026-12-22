"""The ship gate judges pages loaded by a real browser in its own namespace."""

import contextlib
import dataclasses
import http.client
import os
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import NoReturn
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
from django.test import TestCase

from e2e.browser.site import BrokenSite
from teatree.config.control_database import URL_SETTING
from teatree.core.management.commands import pr as pr_command
from teatree.core.models import Ticket, Worktree
from teatree.types import RunCommand
from teatree.utils.run import run_checked
from teatree.visual_qa import MAX_PAGES, TOTAL_TIMEOUT_S
from teatree.visual_qa_server import SERVER_START_TIMEOUT_S, ServerSpec, VisualQAUnavailableError, served_app
from tests._core_test_overlay import TeatreeOverlay, TeatreeRuntime  # noqa: PLC2701 — the suite's own overlay

TEARDOWN_WAIT_S = 5.0


def _fail(message: str) -> NoReturn:
    raise AssertionError(message)


def _eventually(condition: Callable[[], bool], failure: str) -> None:
    deadline = time.monotonic() + TEARDOWN_WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            _fail(failure)
        time.sleep(0.05)


@contextlib.contextmanager
def _closed_loopback_port() -> Generator[int]:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        yield reservation.getsockname()[1]


def _accepts_connections(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _pids_holding_port(port: int) -> list[int]:
    marker = f"T3_VISUAL_QA_PORT={port}".encode()
    holders = []
    for environ in Path("/proc").glob("[0-9]*/environ"):
        with contextlib.suppress(OSError):
            if marker in environ.read_bytes().split(b"\0"):
                holders.append(int(environ.parent.name))
    return holders


def _get_status(port: int, path: str) -> int:
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as connection:
        connection.request("GET", path)
        return connection.getresponse().status


@pytest.mark.timeout(SERVER_START_TIMEOUT_S + TOTAL_TIMEOUT_S)
class TestVisualQAGateLiveBrowser(TestCase):
    def setUp(self) -> None:
        self.site = BrokenSite()
        self.site.start()
        self.ticket = Ticket.objects.create(overlay="test", issue_url="https://example.test/issues/5239")
        self.worktree = Worktree.objects.create(
            ticket=self.ticket, overlay="test", repo_path=str(Path.cwd()), branch="visual-qa"
        )

    def tearDown(self) -> None:
        self.site.stop()

    def _hook_command(self) -> RunCommand:
        return TeatreeRuntime().visual_qa_server(self.worktree)

    def _run_gate(self, target: str, *, port: int | None = None, skip_reason: str = "") -> dict[str, object] | None:
        overlay = MagicMock()
        overlay.visual_qa_targets.return_value = [target]
        overlay.visual_qa_server.return_value = None
        live_port = port or int(self.site.origin.rsplit(":", 1)[1])
        with (
            patch("teatree.core.management.commands._ship.visual_qa_gate.get_overlay", return_value=overlay),
            patch("teatree.visual_qa.changed_files", return_value=["a.html"]),
            patch(
                "teatree.core.management.commands._e2e_resolvers._disc.compose_frontend_port", return_value=live_port
            ),
            patch(
                "teatree.core.management.commands._e2e_resolvers._disc.detect_local_address", return_value="127.0.0.1"
            ),
        ):
            gate = pr_command.__dict__["_run_visual_qa_gate"]
            return gate(self.ticket, self.worktree, skip_reason=skip_reason)

    def test_clean_page_passes_with_a_real_browser(self) -> None:
        result = self._run_gate("/clean")
        if result is not None:
            _fail(f"clean page did not pass: {result}")
        self.ticket.refresh_from_db()
        if self.ticket.extra["visual_qa"]["pages_checked"] != 1:
            _fail("clean page was not checked")
        if self.ticket.extra["visual_qa"]["errors"] != 0:
            _fail("clean page had findings")

    def test_console_error_and_missing_asset_refuse(self) -> None:
        refusal = self._run_gate("/broken")

        if refusal is None:
            _fail("broken page passed")
        if "REFUSED" not in str(refusal["error"]):
            _fail("broken page was not refused")
        self.ticket.refresh_from_db()
        kinds = {error["kind"] for detail in self.ticket.extra["visual_qa"]["details"] for error in detail["errors"]}
        if not {"console", "http"} <= kinds:
            _fail(f"missing browser findings: {kinds}")

    def test_closed_port_is_did_not_run_not_a_content_finding(self) -> None:
        with _closed_loopback_port() as port:
            refusal = self._run_gate("/clean", port=port)

        if refusal is None or not str(refusal["error"]).startswith("[gate:visual_qa] DID NOT RUN"):
            _fail(f"a refused connection was not reported as DID NOT RUN: {refusal}")
        self.ticket.refresh_from_db()
        evidence = self.ticket.extra["visual_qa"]
        if evidence["errors"] != 0 or any(detail["errors"] for detail in evidence["details"]):
            _fail(f"a refused connection became a content finding: {evidence['details']}")
        if "ERR_CONNECTION_REFUSED" not in evidence["unchecked_reasons"]["/clean"]:
            _fail(f"the refusal was not recorded: {evidence['unchecked_reasons']}")

    def test_skip_over_a_closed_port_still_records_the_bypass_evidence(self) -> None:
        with _closed_loopback_port() as port:
            result = self._run_gate("/clean", port=port, skip_reason="owner approved")

        if result is not None:
            _fail(f"the skip did not bypass the gate: {result}")
        self.ticket.refresh_from_db()
        evidence = self.ticket.extra["visual_qa"]
        bypass = evidence["bypass"]
        head = run_checked(["git", "rev-parse", "HEAD"]).stdout.strip()
        if (bypass["reason"], bypass["head_sha"]) != ("owner approved", head):
            _fail(f"bypass does not name the reason and the real head: {bypass}")
        if datetime.fromisoformat(bypass["at"]).tzinfo is None:
            _fail(f"bypass time is not timezone-aware: {bypass['at']}")
        if "ERR_CONNECTION_REFUSED" not in evidence["unchecked_reasons"]["/clean"]:
            _fail(f"the skipped run lost its evidence: {evidence['unchecked_reasons']}")

    def test_real_checkout_hook_serves_all_dashboard_and_admin_targets(self) -> None:
        self.ticket.overlay = "t3-teatree"
        self.ticket.save(update_fields=["overlay"])
        self.worktree.overlay = "t3-teatree"
        self.worktree.extra = {"worktree_path": str(Path.cwd())}
        self.worktree.save(update_fields=["overlay", "extra"])
        with (
            patch("teatree.core.management.commands._ship.visual_qa_gate.get_overlay", return_value=TeatreeOverlay()),
            patch(
                "teatree.visual_qa.changed_files",
                return_value=["src/teatree/dash/templates/dash/sessions.html"],
            ),
            patch("teatree.core.management.commands._ship.visual_qa_gate.git.head_sha", return_value="a" * 40),
        ):
            gate = pr_command.__dict__["_run_visual_qa_gate"]
            result = gate(self.ticket, self.worktree)

        if result is not None:
            _fail(f"checkout gate did not pass: {result}")
        self.ticket.refresh_from_db()
        evidence = self.ticket.extra["visual_qa"]
        if evidence["pages_checked"] != MAX_PAGES:
            _fail(f"wrong page count: {evidence['pages_checked']}")
        if evidence["errors"] != 0:
            _fail(f"browser findings: {evidence['details']}")
        if not evidence["base_url"].startswith("http://127.0.0.1:"):
            _fail(f"not served beside the browser: {evidence['base_url']}")
        if not any(detail["url"].endswith("/dash/board/") for detail in evidence["details"]):
            _fail("dashboard board was not checked")

    def test_real_checkout_server_spares_the_live_databases_and_leaves_nothing_behind(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="visual-qa-live-")))
        control_dir = root / "control-db"
        control_dir.mkdir()
        live_overrides = {
            URL_SETTING: "postgresql://live:live@127.0.0.1:1/live",
            "T3_CONTROL_DB_DIR": str(control_dir),
        }
        spec = ServerSpec(self._hook_command(), str(Path.cwd()), lambda: None)

        with patch.dict(os.environ, live_overrides), served_app(spec) as served:
            port = urlsplit(served.base_url).port or _fail(f"no port in {served.base_url}")
            scratch = served.log_path.parent
            status = _get_status(port, "/dash/board/")
            running = _pids_holding_port(port)

        if status != HTTPStatus.OK:
            _fail(f"the real checkout server answered {status}")
        if not running:
            _fail("the /proc scan cannot see the running server")
        _eventually(lambda: not _accepts_connections(port), f"port {port} still accepts connections")
        _eventually(lambda: not _pids_holding_port(port), f"processes still hold port {port}")
        if scratch.exists():
            _fail(f"scratch directory survived: {scratch}")
        if any(control_dir.iterdir()):
            _fail("the live control state changed")

    def test_server_refuses_a_teatree_imported_from_outside_the_checkout(self) -> None:
        checkout_package = (Path.cwd() / "src" / "teatree").resolve()
        with tempfile.TemporaryDirectory(prefix="visual-qa-foreign-") as scratch:
            foreign_package = Path(scratch).resolve() / "teatree"
            foreign_package.mkdir()
            (foreign_package / "__init__.py").write_text(f"__path__.append({str(checkout_package)!r})\n")
            hook = self._hook_command()
            foreign = dataclasses.replace(hook, env={**hook.env, "PYTHONPATH": str(foreign_package.parent)})

            with (
                pytest.raises(VisualQAUnavailableError) as refusal,
                served_app(ServerSpec(foreign, str(Path.cwd()), lambda: None)),
            ):
                pass

        for location in (foreign_package, checkout_package):
            if str(location) not in str(refusal.value):
                _fail(f"the refusal does not name {location}: {refusal.value}")

    def test_missing_checkout_server_script_is_did_not_run(self) -> None:
        overlay = TeatreeOverlay()
        hook = self._hook_command()
        script = hook.args[-1]
        with tempfile.TemporaryDirectory(prefix="visual-qa-no-script-") as empty:
            command = RunCommand(args=[sys.executable, script], cwd=Path(empty), env=hook.env)
            with (
                patch("teatree.core.management.commands._ship.visual_qa_gate.get_overlay", return_value=overlay),
                patch.object(overlay, "visual_qa_server", return_value=command),
                patch(
                    "teatree.visual_qa.changed_files", return_value=["src/teatree/dash/templates/dash/sessions.html"]
                ),
            ):
                gate = pr_command.__dict__["_run_visual_qa_gate"]
                result = gate(self.ticket, self.worktree)

        if result is None or not str(result["error"]).startswith("[gate:visual_qa] DID NOT RUN"):
            _fail(f"missing script was not reported as DID NOT RUN: {result}")
        self.ticket.refresh_from_db()
        if script not in self.ticket.extra["visual_qa"]["not_run_reason"]:
            _fail(f"{script} was absent from the recorded reason")

    def test_broken_checkout_template_is_refused(self) -> None:
        source = Path.cwd()
        with tempfile.TemporaryDirectory(prefix="visual-qa-broken-branch-") as scratch:
            branch = Path(scratch)
            shutil.copytree(
                source / "src" / "teatree", branch / "src" / "teatree", ignore=shutil.ignore_patterns("__pycache__")
            )
            shutil.copytree(source / "e2e", branch / "e2e", ignore=shutil.ignore_patterns("__pycache__"))
            template = branch / "src" / "teatree" / "dash" / "templates" / "dash" / "board.html"
            template.write_text(
                template.read_text().replace(
                    "{% block content %}", "{% block content %}<script>console.error('broken-template')</script>", 1
                )
            )
            self.worktree.repo_path = str(branch)
            self.worktree.save(update_fields=["repo_path"])
            overlay = TeatreeOverlay()
            command = RunCommand(
                args=[sys.executable, "e2e/dash/serve.py"],
                cwd=branch,
                env={
                    "DJANGO_SETTINGS_MODULE": "e2e.dash.settings",
                    "PYTHONPATH": os.pathsep.join((str(branch / "src"), str(branch), str(source))),
                    "XDG_DATA_HOME": str(branch / "data"),
                },
            )
            with (
                patch("teatree.core.management.commands._ship.visual_qa_gate.get_overlay", return_value=overlay),
                patch.object(overlay, "visual_qa_server", return_value=command),
                patch("teatree.visual_qa.changed_files", return_value=["src/teatree/dash/templates/dash/board.html"]),
            ):
                gate = pr_command.__dict__["_run_visual_qa_gate"]
                result = gate(self.ticket, self.worktree)

        if result is None or not str(result["error"]).startswith("[gate:visual_qa] REFUSED"):
            _fail(f"broken branch was not refused: {result}")
        self.ticket.refresh_from_db()
        details = self.ticket.extra["visual_qa"]["details"]
        if not any(
            error["kind"] == "console" and "broken-template" in error["message"]
            for detail in details
            for error in detail["errors"]
        ):
            _fail("the broken template finding was not recorded")
