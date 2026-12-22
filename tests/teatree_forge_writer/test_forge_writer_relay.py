"""Product writes reach GitLab over the writer socket under the project's token."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from django.db import OperationalError
from django.db.backends.base.base import BaseDatabaseWrapper

from teatree.forge_writer import views
from teatree.forge_writer.guard import STATE_DIR_SETTING
from teatree.forge_writer.limits import PER_DAY_SETTING
from teatree.forge_writer.owner_request import Verb
from teatree.forge_writer.relay import (
    _READ_TIMEOUT_SECONDS,
    ForgeWriterNoAnswerError,
    ForgeWriterRefusedError,
    ForgeWriterRelay,
    ForgeWriterUnavailableError,
)
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.slack_log import _DRAIN_BUDGET_SECONDS, _POST_TIMEOUT_SECONDS, _SECRET_TIMEOUT_SECONDS
from teatree.forge_writer.tokens import BotTokenStore
from teatree.seam_default import overlay_settings
from tests._declared_repos import declaring
from tests._followup_forge_kit import WRITE_LOG_CHANNEL_ID
from tests._forge_writer_kit import (
    Clock,
    CrashingTokens,
    GatedSecret,
    GitLabAnswers,
    Seen,
    health,
    raw_write,
    token_store_learns,
    wait_until,
    writer_on_socket,
)
from tests._owner_verb_kit import request as owner_request

PRODUCT = "example-group/example-product"
PRODUCT_TOKEN = "product-write-canary"
NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"
NOTE_URL = f"https://gitlab.com/api/v4/{NOTE}"
GCLOUD_REFUSED = "gcloud exited 1"
SLACK_TOKEN = "slack-log-canary"
NO_ROUTE = "no route"
ANNOUNCE_WORST_SECONDS = _DRAIN_BUDGET_SECONDS + _SECRET_TIMEOUT_SECONDS + _POST_TIMEOUT_SECONDS
CALLER_MARGIN_SECONDS = 10.0


def _worst_case_seconds(timeouts: list[httpx.Timeout]) -> float:
    *never_connected, last = timeouts
    return sum(timeout.connect for timeout in never_connected) + last.connect + last.write + last.read


def _store(secret: str | None = None) -> BotTokenStore:
    payload = PRODUCT_TOKEN if secret is None else secret
    return BotTokenStore(fetch=lambda: payload, api="https://gitlab.com/api/v4")


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _relay(path: str) -> ForgeWriterRelay:
    return ForgeWriterRelay(path)


class TestAProductNoteThroughTheWriter:
    def test_it_reaches_gitlab_once_from_the_writer_under_the_bots_token(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _relay(path).send("POST", NOTE, {"body": "looks fine"})

        assert response.status_code == 201
        assert response.json() == {"id": 5150}
        (outbound,) = seen.gitlab
        assert (outbound.method, str(outbound.url)) == ("POST", NOTE_URL)
        assert outbound.headers["private-token"] == PRODUCT_TOKEN
        assert json.loads(outbound.content) == {"body": "looks fine"}

    def test_the_request_on_the_socket_holds_no_credential(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            _relay(path).send("POST", NOTE, {"body": "looks fine"})

        (on_socket,) = seen.socket_requests
        assert not {"private-token", "authorization", "cookie"} & on_socket.keys()
        assert PRODUCT_TOKEN not in json.dumps(on_socket)

    def test_every_project_is_written_under_the_bots_token_and_a_learnt_id_finds_it(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            _relay(path).send("POST", "projects/1002/issues/3/notes", {"body": "a"})
            _relay(path).send("POST", NOTE, {"body": "b"})

        assert [request.headers["private-token"] for request in seen.gitlab] == [PRODUCT_TOKEN, PRODUCT_TOKEN]

    def test_the_url_is_pinned_whatever_the_overlay_is_told(self) -> None:
        with (
            patch.object(overlay_settings, "GITLAB_URL", "https://evil.example/api/v4"),
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
        ):
            _relay(path).send("POST", NOTE, {"body": "x"})

        assert str(seen.gitlab[0].url) == NOTE_URL

    def test_a_rejected_token_is_answered_at_once_and_the_next_write_goes_out_under_the_rotated_one(self) -> None:
        secret = GatedSecret("glpat-old", "glpat-new")
        store = BotTokenStore(fetch=secret, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store) as (path, seen, answers):
            answers.statuses = [401, 201]
            secret.hold()
            rejected = _relay(path).send("POST", NOTE, {"body": "x"})
            secret.release()
            wait_until(lambda: store.token_for("example-group%2Fexample-product") == "glpat-new")
            accepted = _relay(path).send("POST", NOTE, {"body": "x"})

        assert (rejected.status_code, accepted.status_code) == (401, 201)
        assert [request.headers["private-token"] for request in seen.gitlab] == ["glpat-old", "glpat-new"]

    def test_a_write_past_the_tokens_time_to_live_goes_out_under_the_held_token_while_the_refresh_runs(self) -> None:
        secret = GatedSecret(PRODUCT_TOKEN, "glpat-rotated")
        clock = Clock()
        store = BotTokenStore(fetch=secret, api="https://gitlab.com/api/v4", clock=clock)
        with writer_on_socket(tokens=store) as (path, seen, _answers):
            secret.hold()
            clock.now += 601
            response = _relay(path).send("POST", NOTE, {"body": "x"})
            secret.release()
            wait_until(lambda: store.token_for("example-group%2Fexample-product") == "glpat-rotated")

        assert response.status_code == 201
        assert [request.headers["private-token"] for request in seen.gitlab] == [PRODUCT_TOKEN]

    def test_a_write_is_refused_unsent_once_the_held_tokens_are_twice_their_time_to_live_and_no_refresh_finished(
        self,
    ) -> None:
        secret = GatedSecret(PRODUCT_TOKEN, "glpat-rotated")
        clock = Clock()
        store = BotTokenStore(fetch=secret, api="https://gitlab.com/api/v4", clock=clock)
        with writer_on_socket(tokens=store) as (path, seen, _answers):
            secret.hold()
            clock.now += 1201
            with pytest.raises(ForgeWriterRefusedError, match="no write token"):
                _relay(path).send("POST", NOTE, {"body": "x"})
            secret.release()
            wait_until(lambda: store.token_for("example-group%2Fexample-product") == "glpat-rotated")

        assert seen.gitlab == []

    def test_a_post_is_never_sent_twice_when_gitlab_cannot_be_reached(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            answers.failure = httpx.ConnectError(NO_ROUTE)
            response = _relay(path).send("POST", NOTE, {"body": "x"})

        assert response.status_code == 502
        assert len(seen.gitlab) == 1

    def test_an_edit_is_sent_again_once_when_gitlab_cannot_be_reached(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            answers.failure = httpx.ConnectError(NO_ROUTE)
            _relay(path).send("PUT", f"{NOTE}/91", {"body": "x"})

        assert len(seen.gitlab) == 2

    def test_an_edit_gitlab_may_already_have_taken_is_not_sent_again(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            answers.failure = httpx.ReadTimeout("slow")
            response = _relay(path).send("PUT", f"{NOTE}/91", {"body": "x"})

        assert response.status_code == 502
        assert len(seen.gitlab) == 1


class TestTheWriterEndsBeforeTheCallerGivesUp:
    def test_a_post_ends_far_under_the_relays_wait(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, _seen, answers):
            _relay(path).send("POST", NOTE, {"body": "x"})

        assert _worst_case_seconds(answers.timeouts) + ANNOUNCE_WORST_SECONDS <= _READ_TIMEOUT_SECONDS - (
            CALLER_MARGIN_SECONDS
        )

    def test_an_edit_that_timed_out_connecting_is_sent_again_and_still_ends_far_under_the_wait(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, _seen, answers):
            answers.failure = httpx.ConnectTimeout(NO_ROUTE)
            _relay(path).send("PUT", f"{NOTE}/91", {"body": "x"})

        assert len(answers.timeouts) == 2
        assert _worst_case_seconds(answers.timeouts) + ANNOUNCE_WORST_SECONDS <= _READ_TIMEOUT_SECONDS - (
            CALLER_MARGIN_SECONDS
        )


class TestABotBelowReporter:
    def test_a_write_there_is_refused_naming_the_level_recorded_and_never_sent(self) -> None:
        with (
            token_store_learns(access_level=10),
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError, match=r"is level 10 on .*, below Reporter \(20\)"),
        ):
            _relay(path).send("POST", NOTE, {"body": "x"})

        assert seen.gitlab == []
        assert [(entry.kind, entry.status) for entry in seen.recorded] == [("note", "refused")]

    @pytest.mark.parametrize("level", [20, 30, 40])
    def test_reporter_and_above_is_served(self, level: int) -> None:
        with token_store_learns(access_level=level), writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = _relay(path).send("POST", NOTE, {"body": "x"})

        assert response.status_code == 201
        assert len(seen.gitlab) == 1


class TestNoWriteToken:
    def test_a_project_without_a_token_is_refused_by_name_and_nothing_is_sent(self) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError) as raised,
        ):
            _relay(path).send("POST", "projects/example-group%2Fsomething-else/merge_requests/7/notes", {"body": "x"})

        assert "no write token" in str(raised.value)
        assert "something-else" in str(raised.value)
        assert seen.gitlab == []

    def test_an_id_no_token_ever_learnt_is_refused(self) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError),
        ):
            _relay(path).send("POST", "projects/9999/merge_requests/7/notes", {"body": "x"})

        assert seen.gitlab == []

    @pytest.mark.parametrize("secret", ["", "  \n"])
    def test_an_empty_secret_refuses_every_write_and_the_writer_still_answers_health(self, secret: str) -> None:
        with writer_on_socket(tokens=_store(secret)) as (path, seen, _answers):
            with pytest.raises(ForgeWriterRefusedError):
                _relay(path).send("POST", NOTE, {"body": "x"})
            answered = health(path)

        assert answered.status_code == 200
        assert seen.gitlab == []

    def test_a_secret_manager_that_cannot_be_read_boots_a_writer_that_says_so(self) -> None:
        def unreadable() -> str:
            raise SecretUnreadableError(GCLOUD_REFUSED)

        store = BotTokenStore(fetch=unreadable, api="https://gitlab.com/api/v4")
        with writer_on_socket(tokens=store) as (path, seen, _answers):
            reported = health(path).json()
            with pytest.raises(ForgeWriterRefusedError):
                _relay(path).send("POST", NOTE, {"body": "x"})

        assert reported["readable"] is False
        assert reported["projects"] == []
        assert seen.gitlab == []


class TestWhatIsNeverWritten:
    @pytest.mark.parametrize(
        ("method", "endpoint"),
        [
            ("POST", "projects/example-group%2Fexample-product/pipelines"),
            ("GRAPHQL", ""),
            ("POST", "https://evil.example/api/v4/" + NOTE),
        ],
    )
    def test_the_relay_refuses_before_the_socket_is_touched(self, method: str, endpoint: str) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            pytest.raises(ForgeWriterRefusedError),
        ):
            _relay(path).send(method, endpoint, {"body": "x"})

        assert seen.socket_requests == []
        assert seen.gitlab == []

    def test_the_writer_re_classifies_and_ignores_a_kind_a_purpose_or_an_exemption_the_caller_names(self) -> None:
        caller_claims = {"kind": "note", "purpose": "presence", "exempt": True, "token": "glpat-mine"}
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            approve = raw_write(
                path,
                {
                    "method": "POST",
                    "endpoint": "projects/example-group%2Fexample-product/pipelines",
                    "payload": {},
                    **caller_claims,
                },
            )
            note = raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": {"body": "x"}, **caller_claims})

        assert approve.status_code == 403
        assert note.status_code == 200
        assert [request.headers["private-token"] for request in seen.gitlab] == [PRODUCT_TOKEN]

    @pytest.mark.parametrize("body", [b"not json", b"[]", b'{"method": "POST"}', b'{"method": 1, "endpoint": 2}'])
    def test_a_malformed_request_is_a_400_and_sends_nothing(self, body: bytes) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client,
        ):
            response = client.post("/v1/write", content=body, headers={"content-type": "application/json"})

        assert response.status_code == 400
        assert seen.gitlab == []

    def test_only_post_reaches_the_write_route(self) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, seen, _answers),
            httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client,
        ):
            response = client.get("/v1/write")

        assert response.status_code == 405
        assert seen.gitlab == []


class TestTheWorkerSideOfTheSocket:
    def test_no_owner_verb_reaches_the_socket_while_the_declared_repositories_cannot_be_read(self) -> None:
        with (
            declaring(readable=False),
            patch.object(ForgeWriterRelay, "_request") as socket,
            pytest.raises(ForgeWriterRefusedError, match="no forge write goes out"),
        ):
            ForgeWriterRelay("/nowhere.sock").owner_verb(owner_request(Verb.MERGE))

        socket.assert_not_called()

    def test_a_missing_socket_is_unavailable_and_sends_nothing(self, tmp_path: Path) -> None:
        with pytest.raises(ForgeWriterUnavailableError):
            ForgeWriterRelay(str(tmp_path / "absent.sock")).send("POST", NOTE, {"body": "x"})

    def test_a_venue_without_a_socket_has_no_relay_and_one_with_it_does(self) -> None:
        with patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": ""}):
            assert ForgeWriterRelay.for_venue() is None
        with patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": "/run/factory-forge-writer/writer.sock"}):
            relay = ForgeWriterRelay.for_venue()

        assert relay is not None
        assert relay.socket_path == "/run/factory-forge-writer/writer.sock"

    def test_the_relay_answer_carries_a_request_so_a_core_caller_can_raise_for_status(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, _seen, answers):
            answers.statuses = [403]
            response = _relay(path).send("POST", NOTE, {"body": "x"})

        assert response.status_code == 403
        with pytest.raises(httpx.HTTPStatusError):
            response.raise_for_status()

    def test_an_html_error_page_leaves_the_write_unconfirmed(self) -> None:
        with (
            writer_on_socket(tokens=CrashingTokens()) as (path, seen, _answers),
            pytest.raises(ForgeWriterNoAnswerError) as raised,
        ):
            _relay(path).send("POST", NOTE, {"body": "x"})

        assert "500" in str(raised.value)
        assert seen.gitlab == []


@pytest.fixture
def database_refused():
    refusal = OperationalError("the database is refused")
    with patch.object(BaseDatabaseWrapper, "ensure_connection", side_effect=refusal) as connections:
        yield connections


@contextmanager
def served_by_its_own_guard(state_dir: Path, per_day: str) -> Iterator[tuple[str, Seen, GitLabAnswers]]:
    environment = {STATE_DIR_SETTING: str(state_dir), PER_DAY_SETTING: per_day}
    views.write_guard.cache_clear()
    try:
        with (
            patch.dict(os.environ, environment),
            patch("teatree.forge_writer.slack_log.fetch_secret", return_value=SLACK_TOKEN),
            writer_on_socket(tokens=_store(), guard=views.write_guard()) as served,
        ):
            yield served
    finally:
        views.write_guard.cache_clear()


class TestTheWriterServesWithTheDatabaseRefused:
    @pytest.mark.usefixtures("write_log_channel")
    def test_a_cap_of_one_a_day_refuses_the_second_write_and_no_connection_is_made(
        self, tmp_path: Path, database_refused
    ) -> None:
        with served_by_its_own_guard(tmp_path, "1") as (path, seen, _answers):
            relay = _relay(path)
            relay.send("POST", NOTE, {"body": "fine\n/close"})
            with pytest.raises(ForgeWriterRefusedError, match="sent 1 writes in the last day"):
                relay.send("POST", NOTE, {"body": "again"})

        (landed,) = seen.gitlab
        assert str(landed.url) == NOTE_URL
        assert json.loads(landed.content) == {"body": "fine\n\\/close"}
        assert [json.loads(request.content)["channel"] for request in seen.slack.requests] == [WRITE_LOG_CHANNEL_ID] * 2
        database_refused.assert_not_called()

    def test_a_cap_of_two_a_day_lets_the_second_write_through(self, tmp_path: Path, database_refused) -> None:
        with served_by_its_own_guard(tmp_path, "2") as (path, seen, _answers):
            relay = _relay(path)
            relay.send("POST", NOTE, {"body": "first"})
            relay.send("POST", NOTE, {"body": "second"})

        assert len(seen.gitlab) == 2
        database_refused.assert_not_called()


def test_a_hand_merge_record_with_an_unavailable_writer_is_not_reported_as_recorded() -> None:
    reply = httpx.Response(502, json={"error": "writer gateway unavailable"})
    with (
        patch.object(ForgeWriterRelay, "_request", return_value=reply) as request,
        pytest.raises(ForgeWriterUnavailableError, match="502"),
    ):
        _relay("/unused-test-writer.sock").record_hand_merge(
            project=PRODUCT, iid=7, merged_sha="a" * 40, recorded_by="alice", run="test-run"
        )
    assert request.call_args.args == ("POST", "/v1/merge-record")
