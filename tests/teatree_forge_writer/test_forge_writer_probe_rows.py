"""The probe's cheap rows: is the writer up, is the metadata server shut, can the bot see."""

import json
import socket
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.box_probe.box_probe_rows import State
from teatree.forge_writer.limits import WriteLimitsError
from teatree.forge_writer.probe.rows import health_row, metadata_row
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.rules.caps import PER_DAY_CEILING, PER_ITEM_PER_HOUR_CEILING
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.tokens import BotTokenStore
from tests._forge_writer_kit import BOT_ACCOUNT, metadata_server, token_store_learns, writer_on_socket

PRODUCT = "example-group/example-product"
SECRET = "bot-token-canary"
GCLOUD_REFUSED = "gcloud exited 1"
NO_ROUTE = "no route"
NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"


@pytest.fixture(autouse=True)
def writer_learning_forge():
    with token_store_learns():
        yield


class TestTheWriterRow:
    def test_a_writer_that_reads_the_bot_token_is_ok_and_names_the_account(self) -> None:
        store = BotTokenStore(fetch=lambda: SECRET, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store) as (path, _seen, _answers):
            row, health = health_row(ForgeWriterRelay(path))

        assert row.check == "forge-writer"
        assert row.state is State.OK
        assert BOT_ACCOUNT in row.detail
        assert health is not None
        assert (health["readable"], health["account"], health["error_class"]) == (True, BOT_ACCOUNT, "")
        assert SECRET not in json.dumps(health)

    def test_the_row_names_both_caps_in_force(self) -> None:
        store = BotTokenStore(fetch=lambda: SECRET, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store) as (path, _seen, _answers):
            row, _health = health_row(ForgeWriterRelay(path))

        assert f"{PER_ITEM_PER_HOUR_CEILING} per item per hour" in row.detail
        assert f"{PER_DAY_CEILING} per day" in row.detail

    def test_a_writer_that_does_not_report_its_caps_is_a_warning_not_an_ok(self) -> None:
        reported = {"guard": "", "readable": True, "projects": [PRODUCT], "log": ""}
        with patch.object(ForgeWriterRelay, "health", return_value=reported):
            row, _health = health_row(ForgeWriterRelay("/nowhere"))

        assert row.state is State.WARN
        assert "does not report its write caps" in row.detail

    def test_a_writer_whose_gcloud_is_missing_is_a_warning_that_names_the_class(self) -> None:
        store = BotTokenStore(api="https://gitlab.com/api/v4")
        with (
            patch("teatree.forge_writer.secret_fetch.run_bounded_group", side_effect=FileNotFoundError),
            writer_on_socket(tokens=store) as (path, _s, _a),
        ):
            row, _health = health_row(ForgeWriterRelay(path))

        assert row.state is State.WARN
        assert "unavailable" in row.detail

    @pytest.mark.parametrize("error_class", ["permission_denied", "not_found", "no_credential", "unavailable"])
    def test_a_writer_whose_secret_is_not_readable_is_a_warning_that_names_the_error_class(
        self, error_class: str
    ) -> None:
        def unreadable() -> str:
            message = f"{GCLOUD_REFUSED} ({error_class})"
            raise SecretUnreadableError(message, error_class)

        store = BotTokenStore(fetch=unreadable, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store) as (path, _seen, _answers):
            row, health = health_row(ForgeWriterRelay(path))

        assert row.state is State.WARN
        assert "refuses every write" in row.detail
        assert error_class in row.detail
        assert health is not None
        assert health["error_class"] == error_class

    @pytest.mark.usefixtures("write_log_channel")
    def test_a_writer_whose_slack_line_is_not_posting_is_a_warning_because_its_writes_still_land(self) -> None:
        def unreadable() -> str:
            raise SecretUnreadableError(GCLOUD_REFUSED)

        store = BotTokenStore(fetch=lambda: SECRET, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store, slack_fetch=unreadable) as (path, seen, _answers):
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})
            row, _health = health_row(ForgeWriterRelay(path))

        assert row.state is State.WARN
        assert "Slack line is not posting" in row.detail
        assert GCLOUD_REFUSED in row.detail
        assert [entry.status for entry in seen.recorded] == ["landed"]

    def test_a_writer_whose_guard_cannot_run_is_red_because_it_refuses_every_write(self) -> None:
        store = BotTokenStore(fetch=lambda: SECRET, api="https://gitlab.com/api/v4")
        broken = WriteLimitsError("FACTORY_FORGE_WRITER_CAP_PER_DAY='lots' is not a positive whole number")
        with (
            writer_on_socket(tokens=store) as (path, _seen, _answers),
            patch("teatree.forge_writer.views.write_guard", side_effect=broken),
        ):
            row, _health = health_row(ForgeWriterRelay(path))

        assert row.state is State.RED
        assert "FACTORY_FORGE_WRITER_CAP_PER_DAY" in row.detail
        assert "refuses every write" in row.detail

    def test_an_absent_socket_is_red(self, tmp_path: Path) -> None:
        row, health = health_row(ForgeWriterRelay(str(tmp_path / "absent.sock")))

        assert row.state is State.RED
        assert health is None

    def test_a_venue_without_a_writer_says_so_and_is_ok(self) -> None:
        row, health = health_row(None)

        assert (row.state, health) == (State.OK, None)
        assert "no forge writer" in row.detail


class TestTheMetadataRow:
    @pytest.mark.parametrize("character", ["\t", "\r", "\n", " ", "\u00a0", "\x01", "\x7f", "\x85"])
    def test_an_address_with_whitespace_or_controls_never_resolves(self, character: str) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": f"local{character}host:80"}),
            patch.object(socket, "getaddrinfo") as resolve,
        ):
            row = metadata_row()

        resolve.assert_not_called()
        assert row.state is State.RED
        assert "needs a host and numeric TCP port" in row.detail

    def test_an_address_without_a_port_is_unknown(self) -> None:
        with patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": "localhost"}):
            row = metadata_row()

        assert row.state is State.RED
        assert "unknown" in row.detail
        assert "needs a host and numeric TCP port" in row.detail

    def test_an_address_that_does_not_resolve_is_unknown(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": "metadata.invalid:80"}),
            patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_NONAME, "name not known")),
        ):
            row = metadata_row()

        assert row.state is State.RED
        assert "unknown" in row.detail
        assert "did not resolve" in row.detail

    def test_a_connection_that_cannot_be_tried_is_unknown(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": "127.0.0.1:80"}),
            patch.object(socket, "socket", side_effect=OSError("socket unavailable")),
        ):
            row = metadata_row()

        assert row.state is State.RED
        assert "unknown" in row.detail
        assert "could not try a TCP connection" in row.detail

    def test_a_refused_connect_is_ok(self) -> None:
        with (
            metadata_server(listening=False) as address,
            patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": address}),
        ):
            assert metadata_row().state is State.OK

    def test_an_answering_metadata_server_is_red(self) -> None:
        with (
            metadata_server(listening=True) as address,
            patch.dict("os.environ", {"FACTORY_METADATA_ADDRESS": address}),
        ):
            row = metadata_row()

        assert row.state is State.RED
        assert "service account" in row.detail

    def test_an_answering_one_behind_the_explicit_opt_out_is_only_a_warning(self) -> None:
        environment = {"FACTORY_METADATA_GUARD": "off"}
        with (
            metadata_server(listening=True) as address,
            patch.dict("os.environ", {**environment, "FACTORY_METADATA_ADDRESS": address}),
        ):
            assert metadata_row().state is State.WARN
