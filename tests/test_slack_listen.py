"""Tests for ``t3 slack listen`` and ``t3 slack status`` CLI commands."""

import json
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from typer.testing import CliRunner

from teatree.backends.slack.listener_state import LISTENER_SINGLETON, listener_lock_path
from teatree.backends.slack.self_identity import OwnSlackIdentity
from teatree.cli.slack.listen import (
    DRAIN_FAILED_EXIT_CODE,
    DRAIN_FAILED_NOTICE,
    EMPTY_QUEUE_EXIT_CODE,
    _resolve_overlays,
    slack_app,
)
from teatree.core import notify_targets
from teatree.core.models import OperatorIdentity
from teatree.loop.scanners import slack_dm_recorder
from teatree.types import RawAPIDict
from teatree.utils.singleton import singleton
from tests._control_store import ControlStore
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

runner = CliRunner()

_DM_CHANNEL = "D_SELF"
_USER_ID = "U_OPERATOR"


@dataclass
class _RouteAwareFake:
    """Route-aware fake recording routed reactions for the egress path."""

    dm_channel_id: str = _DM_CHANNEL
    user_id: str = _USER_ID
    react_routed_calls: list[tuple[str, str, str]] = field(default_factory=list)

    def _is_self_dm(self, channel: str) -> bool:
        return bool(channel) and channel in {self.dm_channel_id, self.user_id}

    def route_token(self, channel: str) -> str:
        return "xoxb-bot" if self._is_self_dm(channel) else "xoxp-user"

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.react_routed_calls.append((channel, ts, emoji))
        return {"ok": True}

    def open_dm(self, user_id: str) -> str:
        return _DM_CHANNEL

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        return {"ok": True, "ts": "1700000000.0001"}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return "https://slack.example/p1"


class TestResolveOverlays:
    def test_returns_empty_when_no_config(self) -> None:
        assert _resolve_overlays("") == []

    def test_reads_overlays_from_registry(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"myapp": {"messaging_backend": "slack", "slack_token_ref": "test/ref"}})
        with patch("teatree.cli.slack.listen.read_pass", side_effect=["xoxb-bot", "xapp-app"]):
            result = _resolve_overlays("")

        assert len(result) == 1
        assert result[0][0] == "myapp"

    def test_skips_non_slack_overlays(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"myapp": {"messaging_backend": "email"}})
        assert _resolve_overlays("") == []

    def test_warns_when_tokens_missing(self, control_store: ControlStore, capsys) -> None:
        control_store.set_setting(
            "overlays", {"broken": {"messaging_backend": "slack", "slack_token_ref": "broken/ref"}}
        )
        with patch("teatree.cli.slack.listen.read_pass", return_value=""):
            result = _resolve_overlays("")

        assert result == []
        assert "WARN  broken: missing bot or app token in pass at broken/ref" in capsys.readouterr().out

    def test_restricts_to_named_overlay(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "overlays",
            {
                "a": {"messaging_backend": "slack", "slack_token_ref": "a/ref"},
                "b": {"messaging_backend": "slack", "slack_token_ref": "b/ref"},
            },
        )
        with patch("teatree.cli.slack.listen.read_pass", side_effect=["xoxb-bot", "xapp-app"]):
            result = _resolve_overlays("a")

        assert len(result) == 1
        assert result[0][0] == "a"


class TestStatusCommand:
    @pytest.fixture(autouse=True)
    def listener_state(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        lock_path = listener_lock_path()
        lock_path.parent.mkdir(exist_ok=True)
        return lock_path

    def test_no_pid_file(self) -> None:
        result = runner.invoke(slack_app, ["status"])

        assert result.exit_code == 1
        assert "not running" in result.stdout

    def test_stale_pid_file(self, listener_state: Path) -> None:
        listener_state.write_text("999999999\n", encoding="utf-8")
        result = runner.invoke(slack_app, ["status"])

        assert result.exit_code == 1
        assert "not running" in result.stdout
        # read_pid reuses the flock file in place; unlinking it would orphan a live holder's lock.
        assert listener_state.is_file()

    def test_garbled_pid_file(self, listener_state: Path) -> None:
        listener_state.write_text("not-a-number\n", encoding="utf-8")
        result = runner.invoke(slack_app, ["status"])

        assert result.exit_code == 1
        assert "not running" in result.stdout
        # read_pid reuses the flock file in place; unlinking it would orphan a live holder's lock.
        assert listener_state.is_file()

    def test_running_pid(self, listener_state: Path) -> None:
        with singleton(LISTENER_SINGLETON, pid_path=listener_state):
            result = runner.invoke(slack_app, ["status"])

        assert result.exit_code == 0
        assert "running" in result.stdout


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestCheckCommand:
    def test_an_empty_queue_exits_two(self) -> None:
        # Exit 2 (not 1) is deliberate: a crashing drain (Django boot failure,
        # a DB error) also exits 1 with empty stdout, byte-identical to the old
        # "empty queue" signal — see the container entrypoint's slack_drain_loop.
        with patch("teatree.backends.slack.receiver.drain_event_queue", return_value=[]):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == EMPTY_QUEUE_EXIT_CODE

    def test_a_drain_that_cannot_run_exits_distinctly_from_an_empty_queue(self) -> None:
        # An unreadable queue, an unbootstrappable Django or a token error all exited 1
        # with empty stdout - byte-identical to the empty queue the deploy watchdog
        # records as healthy, so the wedge it exists to catch was invisible.
        with patch(
            "teatree.backends.slack.receiver.drain_event_queue",
            side_effect=OSError("queue unreadable"),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == DRAIN_FAILED_EXIT_CODE
        assert DRAIN_FAILED_EXIT_CODE != EMPTY_QUEUE_EXIT_CODE
        assert DRAIN_FAILED_NOTICE in result.stderr
        assert not result.stdout.strip()

    def test_stands_down_when_another_drain_holds_the_lock(self) -> None:
        # The 30s cron can double-fire; a concurrent drain would double-ack the
        # same mentions. A singleton serialises it — a second drain stands down
        # (exit 0) and never touches the queue.
        from teatree.backends.slack.receiver import default_queue_path
        from teatree.utils.singleton import singleton

        pid = default_queue_path().with_name("slack-drain.pid")
        with (
            singleton("slack-drain", pid_path=pid),
            patch("teatree.backends.slack.receiver.drain_event_queue") as drain,
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        drain.assert_not_called()

    def test_prints_user_messages_as_json(self) -> None:
        events = [
            {
                "overlay": "ov1",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "user": _USER_ID,
                    "text": "hello",
                    "ts": "1.0",
                    "channel": _DM_CHANNEL,
                },
            },
            {
                "overlay": "ov1",
                "event": {"type": "app_mention", "user": "U2", "text": "hey @bot", "ts": "2.0", "channel": _DM_CHANNEL},
            },
        ]
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: _RouteAwareFake()),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        lines = result.stdout.strip().splitlines()
        assert len(lines) == 2

    def test_filters_bot_messages(self) -> None:
        events = [
            {"overlay": "ov", "event": {"type": "message", "bot_id": "B1", "text": "bot msg"}},
            {"overlay": "ov", "event": {"type": "message", "subtype": "bot_message", "text": "sub"}},
            {
                "overlay": "ov",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "user": _USER_ID,
                    "text": "human",
                    "channel": _DM_CHANNEL,
                },
            },
        ]
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: _RouteAwareFake()),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        lines = result.stdout.strip().splitlines()
        assert len(lines) == 1
        assert "human" in lines[0]

    def test_a_colleagues_dm_is_neither_emitted_nor_acknowledged(self) -> None:
        def im(user: str, ts: str) -> dict:
            event = {"type": "message", "channel_type": "im", "user": user, "text": "hi", "ts": ts}
            return {"overlay": "ov", "event": {**event, "channel": _DM_CHANNEL}}

        fake = _RouteAwareFake()
        with (
            patch(
                "teatree.backends.slack.receiver.drain_event_queue",
                return_value=[im("U_COLLEAGUE", "1.0"), im(_USER_ID, "2.0")],
            ),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        assert [json.loads(line)["ts"] for line in result.stdout.strip().splitlines()] == ["2.0"]
        assert fake.react_routed_calls == [(_DM_CHANNEL, "2.0", "eyes")]

    def test_a_channel_message_leaves_the_drain_only_as_a_reply_in_a_thread_the_bot_started(self) -> None:
        reply = {"type": "message", "channel_type": "channel", "channel": "C_ADMIN", "user": _USER_ID, "text": "go"}
        reply |= {"ts": "2.0", "thread_ts": "1.0", "parent_user_id": "U_BOT"}
        top_level = {key: value for key, value in reply.items() if key != "thread_ts"} | {"ts": "4.0"}
        never_followed = {**reply, "ts": "5.0", "thread_ts": "0.5", "parent_user_id": _USER_ID}
        in_another_channel = {**reply, "ts": "3.0", "channel": "C_X"}
        events = [{"overlay": "ov", "event": event} for event in (reply, in_another_channel, top_level, never_followed)]
        fake = _RouteAwareFake()
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake),
            patch.object(notify_targets, "admin_card_channel", return_value="C_ADMIN"),
            patch.object(slack_dm_recorder, "resolve_own_identity", return_value=OwnSlackIdentity("U_BOT", "B_BOT")),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert [json.loads(line)["ts"] for line in result.stdout.strip().splitlines()] == ["2.0", "3.0"]
        assert {ts for _channel, ts, _emoji in fake.react_routed_calls} <= {"2.0", "3.0"}

    def test_a_registered_operators_dm_is_emitted_and_acknowledged(self) -> None:
        operator = get_user_model().objects.create_superuser("alice", email="", password="unused")
        OperatorIdentity.objects.create(user=operator, platform="slack", handle="U_SECOND_OPERATOR")
        event = {"type": "message", "channel_type": "im", "user": "U_SECOND_OPERATOR", "text": "hi", "ts": "1.0"}
        fake = _RouteAwareFake()
        with (
            patch(
                "teatree.backends.slack.receiver.drain_event_queue",
                return_value=[{"overlay": "ov", "event": {**event, "channel": _DM_CHANNEL}}],
            ),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        assert [json.loads(line)["ts"] for line in result.stdout.strip().splitlines()] == ["1.0"]
        assert fake.react_routed_calls == [(_DM_CHANNEL, "1.0", "eyes")]

    def test_a_dm_with_no_resolvable_owner_is_not_emitted(self) -> None:
        event = {"type": "message", "channel_type": "im", "user": _USER_ID, "text": "hi", "ts": "1.0"}
        with (
            patch(
                "teatree.backends.slack.receiver.drain_event_queue", return_value=[{"overlay": "ov", "event": event}]
            ),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: None),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == EMPTY_QUEUE_EXIT_CODE

    def test_incomplete_ims_are_skipped_before_backend_resolution(self) -> None:
        events = [
            {"overlay": "ov", "event": {"type": "message", "channel_type": "im", "user": _USER_ID, "text": ""}},
            {"overlay": "ov", "event": {"type": "message", "channel_type": "im", "text": "hi"}},
        ]
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch(
                "teatree.cli.slack.listen.messaging_from_overlay", side_effect=AssertionError("incomplete event")
            ) as resolve,
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == EMPTY_QUEUE_EXIT_CODE
        resolve.assert_not_called()

    def test_ack_on_user_own_dm_stays_ungated(self) -> None:
        """The :eyes: ack on the user's OWN inbound DM stays ungated (self branch)."""
        events = [
            {
                "overlay": "ov",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "user": _USER_ID,
                    "text": "hi",
                    "ts": "1.0",
                    "channel": _DM_CHANNEL,
                },
            },
        ]
        fake = _RouteAwareFake()
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        assert fake.react_routed_calls == [(_DM_CHANNEL, "1.0", "eyes")]

    def test_ack_skips_when_no_backend(self) -> None:
        """No slack backend for the overlay → skip the reaction, do not crash."""
        events = [{"overlay": "ov", "event": {"type": "app_mention", "user": "U1", "text": "hi", "ts": "1.0"}}]
        with (
            patch("teatree.backends.slack.receiver.drain_event_queue", return_value=events),
            patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: None),
        ):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0

    def test_commits_backing_file_after_ack(self, tmp_path: Path, monkeypatch) -> None:
        """The drained file is discarded only after acking the messages."""
        import json

        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        queue = tmp_path / "teatree" / "slack-events.jsonl"
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(
            json.dumps(
                {
                    "overlay": "ov",
                    "event": {
                        "type": "message",
                        "channel_type": "im",
                        "user": _USER_ID,
                        "text": "hi",
                        "ts": "1.0",
                        "channel": _DM_CHANNEL,
                    },
                },
            )
            + "\n",
            encoding="utf-8",
        )

        with patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: _RouteAwareFake()):
            result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 0
        assert not queue.is_file()
        assert not queue.with_suffix(".draining").is_file()

    def test_empty_queue_commits_so_bot_events_do_not_replay(self, tmp_path: Path, monkeypatch) -> None:
        """Bot-only events still discard the backing file (no infinite replay)."""
        import json

        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        queue = tmp_path / "teatree" / "slack-events.jsonl"
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(
            json.dumps({"overlay": "ov", "event": {"type": "message", "bot_id": "B1", "text": "bot"}}) + "\n",
            encoding="utf-8",
        )

        result = runner.invoke(slack_app, ["check"])

        assert result.exit_code == 2
        assert not queue.with_suffix(".draining").is_file()


class TestListenCommand:
    def test_exits_when_no_overlays(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
            patch("teatree.cli.slack.listen._resolve_overlays", return_value=[]),
        ):
            result = runner.invoke(slack_app, ["listen"])

        assert result.exit_code == 1
        assert "No slack-enabled overlays" in result.stdout

    def test_exits_when_already_running(self, tmp_path: Path) -> None:
        from teatree.utils.singleton import singleton

        pid_file = tmp_path / "teatree/slack-listener.pid"
        with (
            singleton("slack-listener", pid_path=pid_file),
            patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
            patch("teatree.backends.slack.listener_state.LISTENER_STANDBY_SECONDS", 0.2),
        ):
            result = runner.invoke(slack_app, ["listen"])

        assert result.exit_code == 1
        assert "already running" in result.stdout

    def test_a_successor_takes_over_once_its_predecessor_lets_go(self, tmp_path: Path) -> None:
        pid_file = tmp_path / "teatree/slack-listener.pid"
        predecessor = ExitStack()
        predecessor.enter_context(singleton("slack-listener", pid_path=pid_file))
        release = threading.Timer(0.3, predecessor.close)
        release.start()
        try:
            with (
                patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
                patch("teatree.cli.slack.listen._resolve_overlays", return_value=[("ov", "xapp", "xoxb")]),
                patch("teatree.cli.slack.listen.run_listener") as run_listener,
            ):
                result = runner.invoke(slack_app, ["listen"])
        finally:
            release.join()

        assert result.exit_code == 0, result.stdout
        assert run_listener.call_count == 1

    def test_replaces_stale_pid_and_proceeds(self, tmp_path: Path) -> None:
        pid_file = tmp_path / "teatree/slack-listener.pid"
        pid_file.parent.mkdir()
        pid_file.write_text("999999999\n", encoding="utf-8")
        with (
            patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
            patch("teatree.cli.slack.listen._resolve_overlays", return_value=[("ov", "xapp", "xoxb")]),
            patch("teatree.cli.slack.listen.run_listener"),
        ):
            result = runner.invoke(slack_app, ["listen"])

        assert result.exit_code == 0
        assert "Listening on ov" in result.stdout

    def test_lock_released_after_run(self, tmp_path: Path) -> None:
        """The flock releases on clean exit so the lock is re-acquirable.

        The lock file itself persists by design (unlinking a path another
        opener may already hold reintroduces a double-acquire race — see
        ``teatree.utils.singleton``); release is proven by re-acquiring,
        not by file absence.
        """
        from teatree.utils.singleton import singleton

        with (
            patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
            patch("teatree.cli.slack.listen._resolve_overlays", return_value=[("ov", "xapp", "xoxb")]),
            patch("teatree.cli.slack.listen.run_listener"),
        ):
            runner.invoke(slack_app, ["listen"])

        pid_file = tmp_path / "teatree/slack-listener.pid"
        with singleton("slack-listener", pid_path=pid_file) as held:
            assert held == pid_file

    def test_lock_released_on_exception(self, tmp_path: Path) -> None:
        from teatree.utils.singleton import singleton

        with (
            patch.dict("os.environ", {"XDG_DATA_HOME": str(tmp_path)}),
            patch("teatree.cli.slack.listen._resolve_overlays", return_value=[("ov", "xapp", "xoxb")]),
            patch("teatree.cli.slack.listen.run_listener", side_effect=RuntimeError("boom")),
        ):
            result = runner.invoke(slack_app, ["listen"])

        assert result.exit_code != 0
        pid_file = tmp_path / "teatree/slack-listener.pid"
        with singleton("slack-listener", pid_path=pid_file) as held:
            assert held == pid_file


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestReactCommand:
    """``t3 slack react`` routes through the on-behalf egress."""

    def _gate(self, tmp_path: Path, monkeypatch, *, forbidding: bool) -> None:
        from teatree.core.models import ConfigSetting

        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": _USER_ID}})
        allow_slack_channels("C_COLLEAGUE")
        seed_forbidding_posture() if forbidding else seed_permitting_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def test_no_backend_exits_1(self, tmp_path: Path, monkeypatch) -> None:
        self._gate(tmp_path, monkeypatch, forbidding=False)
        with patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: None):
            result = runner.invoke(slack_app, ["react", "D1", "1.0", "eyes"])

        assert result.exit_code == 1
        assert "No slack backend" in result.stdout

    def test_self_dm_react_succeeds_ungated(self, tmp_path: Path, monkeypatch) -> None:
        self._gate(tmp_path, monkeypatch, forbidding=True)
        fake = _RouteAwareFake()
        with patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake):
            result = runner.invoke(slack_app, ["react", _DM_CHANNEL, "1.0", "eyes"])

        assert result.exit_code == 0
        assert "Reacted :eyes:" in result.stdout
        assert fake.react_routed_calls == [(_DM_CHANNEL, "1.0", "eyes")]

    def test_colleague_react_blocked_under_ask(self, tmp_path: Path, monkeypatch) -> None:
        self._gate(tmp_path, monkeypatch, forbidding=True)
        fake = _RouteAwareFake()
        with patch("teatree.cli.slack.listen.messaging_from_overlay", lambda _o=None: fake):
            result = runner.invoke(slack_app, ["react", "C_COLLEAGUE", "1.0", "merge"])

        assert result.exit_code == 1
        assert "approve-on-behalf" in result.stdout
        assert fake.react_routed_calls == []
