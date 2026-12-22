"""The Socket Mode listener heartbeat detector.

Functional: writes a real heartbeat JSON to a tmp ``DATA_DIR``, seeds the DB overlay
registry and runs the check, so the parse, the per-overlay judgement and the FAIL
logic are exercised together.
"""

import io
import json
import os
import runpy
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest
from django.test import TestCase
from typer.testing import CliRunner

from teatree.backends.slack.listener_heartbeat import FILENAME, ListenerBeat, read_heartbeat, write_heartbeat
from teatree.backends.slack.listener_state import listener_handoff, listener_lock_path, listener_singleton
from teatree.cli.doctor import self_heal_slack_listener
from teatree.cli.doctor.self_heal_slack_listener import check_slack_listener_alive
from teatree.cli.slack import listen
from teatree.core.models import ConfigSetting
from teatree.utils.singleton import current_context, read_holder, singleton


def _echoes(check: Callable[[], bool]) -> tuple[bool, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        ok = check()
    return ok, buf.getvalue()


class SlackListenerCheckTest(TestCase):
    def setUp(self) -> None:
        self._dir = Path(tempfile.mkdtemp())
        self._patch = mock.patch("teatree.backends.slack.listener_heartbeat.DATA_DIR", self._dir)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _configure(self, *names: str) -> None:
        ConfigSetting.objects.set_value(
            "overlays", {name: {"messaging_backend": "slack", "slack_token_ref": f"slack/{name}"} for name in names}
        )

    def _write_beat(self, stamps: dict[str, int], *, interval: int = 15) -> None:
        now = int(time.time())
        overlays = {name: now - age for name, age in stamps.items()}
        beat = {"updated_at": max(overlays.values()), "interval_seconds": interval, "overlays": overlays}
        (self._dir / FILENAME).write_text(json.dumps(beat), encoding="utf-8")

    def test_no_slack_overlay_passes(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"ov": {"messaging_backend": "noop"}})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is True
        assert out == ""

    def test_absent_heartbeat_with_a_slack_overlay_fails(self) -> None:
        self._configure("ov")

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is False
        assert "FAIL" in out
        assert "ov has no heartbeat" in out

    def test_fresh_heartbeat_is_ok(self) -> None:
        self._configure("ov")
        self._write_beat({"ov": 5})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is True
        assert out == ""

    def test_pod_requires_a_connection_established_by_its_listener(self) -> None:
        self._configure("ov")
        self._write_beat({"ov": 5})
        with mock.patch.dict("os.environ", {"XDG_DATA_HOME": str(self._dir)}):
            path = listener_lock_path()
            with singleton("slack-listener", pid_path=path):
                holder = read_holder(path)
                assert holder is not None
                assert _echoes(lambda: check_slack_listener_alive(local_pod=True))[0] is False
                write_heartbeat("ov", self._dir / FILENAME, acquisition_id="former-receiver")
                assert _echoes(lambda: check_slack_listener_alive(local_pod=True))[0] is False
                write_heartbeat("ov", self._dir / FILENAME, acquisition_id=holder.acquisition_id)
                assert _echoes(lambda: check_slack_listener_alive(local_pod=True))[0] is True

            assert _echoes(lambda: check_slack_listener_alive(local_pod=True))[0] is False

    def test_pod_without_overlays_is_unready(self) -> None:
        self._configure()

        ok, out = _echoes(lambda: check_slack_listener_alive(local_pod=True))

        assert not ok
        assert "FAIL" in out

    def test_pod_cannot_use_the_replacement_listener_heartbeat(self) -> None:
        self._configure("ov")
        foreign_listener = replace(current_context(), hostname="successor")
        with mock.patch.dict("os.environ", {"XDG_DATA_HOME": str(self._dir)}), ExitStack() as opened:
            path = listener_lock_path()
            predecessor = opened.enter_context(ExitStack())
            predecessor.enter_context(singleton("slack-listener", pid_path=path))

            def beat_during_handoff() -> ListenerBeat | None:
                predecessor.close()
                with mock.patch(  # patch-binding: defining-module
                    "teatree.utils.singleton.current_context", return_value=foreign_listener
                ):
                    opened.enter_context(singleton("slack-listener", pid_path=path))
                replacement = read_holder(path)
                assert replacement is not None
                write_heartbeat("ov", self._dir / FILENAME, acquisition_id=replacement.acquisition_id)
                return read_heartbeat(self._dir / FILENAME)

            with mock.patch("teatree.cli.doctor.self_heal_slack_listener.read_heartbeat", beat_during_handoff):
                ok, out = _echoes(lambda: check_slack_listener_alive(local_pod=True))

        assert not ok
        assert "FAIL" in out

    def test_pod_is_unready_until_the_successor_publishes_its_acquisition(self) -> None:
        self._configure("ov")
        with mock.patch.dict("os.environ", {"XDG_DATA_HOME": str(self._dir), "KUBERNETES_SERVICE_HOST": "10.0.0.1"}):
            path = listener_lock_path()
            with singleton("slack-listener", pid_path=path):
                previous = read_holder(path)
                assert previous is not None
                write_heartbeat("ov", self._dir / FILENAME, acquisition_id=previous.acquisition_id)

            observed = []
            truncate = os.ftruncate

            def observe_before_publication(fd: int, length: int) -> None:
                if os.path.samestat(os.fstat(fd), path.stat()):
                    observed.append(_echoes(lambda: check_slack_listener_alive(local_pod=True))[0])
                truncate(fd, length)

            with (
                mock.patch.object(os, "ftruncate", observe_before_publication),
                mock.patch.object(listen, "_resolve_overlays", return_value=[("ov", "xapp", "xoxb")]),
                mock.patch.object(listen, "run_listener"),
            ):
                result = CliRunner().invoke(listen.slack_app, ["listen"])

        assert result.exit_code == 0, result.exception
        assert observed == [False]

    def test_pod_stays_ready_during_another_readiness_probe(self) -> None:
        self._configure("ov")
        with (
            mock.patch.dict("os.environ", {"XDG_DATA_HOME": str(self._dir)}),
            listener_singleton() as lock_path,
        ):
            holder = read_holder(lock_path)
            assert holder is not None
            write_heartbeat("ov", self._dir / FILENAME, acquisition_id=holder.acquisition_id)
            assert check_slack_listener_alive(local_pod=True)

            with listener_handoff(probe=True):
                assert check_slack_listener_alive(local_pod=True)

    def test_pod_readiness_does_not_name_configured_overlays(self) -> None:
        self._configure("sample-overlay")
        with (
            mock.patch.dict("os.environ", {"XDG_DATA_HOME": str(self._dir)}),
            singleton("slack-listener", pid_path=listener_lock_path()),
        ):
            ok, out = _echoes(lambda: check_slack_listener_alive(local_pod=True))

        assert not ok
        assert "FAIL" in out
        assert "sample-overlay" not in out

    def test_pod_readiness_does_not_print_bootstrap_errors(self) -> None:
        out = io.StringIO()
        with (
            mock.patch(  # patch-binding: defining-module
                "teatree.utils.django_bootstrap.ensure_django", side_effect=RuntimeError("db unavailable")
            ),
            redirect_stdout(out),
            pytest.raises(SystemExit) as ended,
        ):
            runpy.run_path(self_heal_slack_listener.__file__, run_name="__main__")

        assert ended.value.code == 1
        assert "FAIL" in out.getvalue()
        assert "db unavailable" not in out.getvalue()

    def test_stale_heartbeat_fails(self) -> None:
        self._configure("ov")
        self._write_beat({"ov": 600})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is False
        assert "stale" in out

    def test_a_dead_second_overlay_fails_while_the_first_is_fresh(self) -> None:
        self._configure("alive", "dead")
        self._write_beat({"alive": 5, "dead": 600})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is False
        assert "dead heartbeat is stale" in out
        assert "alive" not in out

    def test_a_beat_inside_the_floor_is_ok(self) -> None:
        self._configure("ov")
        self._write_beat({"ov": 100})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is True
        assert out == ""

    def test_an_unreadable_registry_fails_the_check(self) -> None:
        with mock.patch(
            "teatree.cli.doctor.self_heal_slack_listener.read_overlay_registry",
            side_effect=RuntimeError("db gone"),
        ):
            ok, out = _echoes(check_slack_listener_alive)

        assert ok is False
        assert "FAIL" in out

    def test_future_heartbeat_fails_the_check(self) -> None:
        self._configure("ov")
        self._write_beat({"ov": -3600})

        ok, out = _echoes(check_slack_listener_alive)

        assert ok is False
        assert "ov has no heartbeat" in out

    def test_malformed_registry_cannot_prove_that_slack_is_disabled(self) -> None:
        for stored in (["incomplete"], {"broken": "unknown"}):
            with self.subTest(stored=stored):
                ConfigSetting.objects.set_value("overlays", stored)

                ok, out = _echoes(check_slack_listener_alive)

                assert ok is False
                assert "FAIL" in out
