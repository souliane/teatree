"""The writer guards and counts writes even when a caller skips the relay."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest
from django.test import Client, SimpleTestCase, override_settings

from teatree.config import repos_row
from teatree.config.control_database import MOUNTED_URL_ID, URL_SETTING
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.forge_writer import views
from teatree.forge_writer.ledger import Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writer.tokens import BotTokenStore
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING
from tests._control_store import ControlStore
from tests._declared_repos import RULED_ACTIONS, declaring, entry, row_of
from tests._forge_writer_kit import (
    BOT_ACCOUNT,
    MIDDLEWARE,
    ROOT_URLCONF,
    fake_slack,
    raw_write,
    token_store_forge,
    token_store_learns,
    writer_on_socket,
)

PRODUCT = "example-group/example-product"
PRODUCT_TOKEN = "product-write-canary"
NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"
OTHER_NOTE = "projects/example-group%2Fexample-product/merge_requests/8/notes"
DRAFT = "projects/example-group%2Fexample-product/merge_requests/7/draft_notes"
LANDED_URL = f"https://gitlab.com/{PRODUCT}/-/merge_requests/7#note_5150"


def _store() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: PRODUCT_TOKEN, api="https://gitlab.com/api/v4")


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _sent_json(request: httpx.Request) -> dict[str, object]:
    return json.loads(request.content)


class TestNoQuickActionReachesGitLab:
    def test_a_slash_command_at_the_start_of_a_line_is_escaped_before_the_send(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "fine\n/close\n/label ~bug"})

        assert _sent_json(seen.gitlab[0]) == {"body": "fine\n\\/close\n\\/label ~bug"}

    def test_a_caller_that_skips_the_relay_gets_the_same_escaping(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": {"body": "/merge"}})

        assert _sent_json(seen.gitlab[0]) == {"body": "\\/merge"}

    def test_every_text_field_is_escaped_and_everything_that_is_not_text_is_not_touched(self) -> None:
        payload = {"note": "/approve", "position": {"new_path": "/a"}, "resolve_discussion": True}
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            ForgeWriterRelay(path).send("POST", DRAFT, payload)

        assert _sent_json(seen.gitlab[0]) == {
            "note": "\\/approve",
            "position": {"new_path": "/a"},
            "resolve_discussion": True,
        }


class TestTheCap:
    def test_the_write_past_the_cap_is_refused_by_name_and_never_sent(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=2)) as (path, seen, _answers):
            relay = ForgeWriterRelay(path)
            relay.send("POST", NOTE, {"body": "1"})
            relay.send("POST", NOTE, {"body": "2"})
            with pytest.raises(ForgeWriterRefusedError, match="2 writes in the last hour"):
                relay.send("POST", NOTE, {"body": "3"})

        assert len(seen.gitlab) == 2

    def test_a_caller_that_skips_the_relay_is_capped_too(self) -> None:
        body = {"method": "POST", "endpoint": NOTE, "payload": {"body": "x"}}
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1)) as (path, seen, _answers):
            first = raw_write(path, body)
            second = raw_write(path, body)

        assert (first.status_code, second.status_code) == (200, 429)
        assert "last hour" in second.json()["refused"]
        assert len(seen.gitlab) == 1

    def test_an_item_number_spelled_with_leading_zeros_shares_one_count(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1)) as (path, seen, _answers):
            statuses = [
                raw_write(path, {"method": "POST", "endpoint": NOTE.replace("/7/", f"/{number}/"), "payload": {}})
                for number in ("7", "07", "007", "0007")
            ]

        assert [status.status_code for status in statuses] == [200, 429, 429, 429]
        assert len(seen.gitlab) == 1
        assert {entry.item for entry in seen.recorded} == {"merge_requests/7"}

    def test_a_numeric_project_id_and_the_path_share_one_count(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1)) as (path, seen, _answers):
            relay = ForgeWriterRelay(path)
            relay.send("POST", NOTE, {"body": "by path"})
            with pytest.raises(ForgeWriterRefusedError, match="last hour"):
                relay.send("POST", "projects/1001/merge_requests/7/notes", {"body": "by id"})

        assert len(seen.gitlab) == 1

    @pytest.mark.parametrize("closed", [True, False])
    @pytest.mark.parametrize("lookup_status", [200, 404])
    @pytest.mark.parametrize("ref", ["1001", "example-group%2Fexample-product"])
    def test_destination_is_read_again_after_the_tokens_project_was_cached(
        self, lookup_status: int, ref: str, *, closed: bool
    ) -> None:
        renamed = "example-group/renamed-product"
        store = _store()

        def lookup(url: str, *, headers: dict[str, str], **kwargs: object) -> httpx.Response:
            if url.endswith(f"/projects/{ref}"):
                return httpx.Response(
                    lookup_status, json={"id": 1001, "path_with_namespace": renamed}, request=httpx.Request("GET", url)
                )
            return token_store_forge(url, headers=headers, **kwargs)

        with writer_on_socket(tokens=store) as (path, seen, _):
            assert store.token_for(ref) == PRODUCT_TOKEN
            with (
                declaring([entry("renamed", renamed, closed=closed)]),
                patch("teatree.forge_client.pool.api.get", lookup),
            ):
                reply = raw_write(
                    path,
                    {
                        "method": "POST",
                        "endpoint": f"projects/{ref}/merge_requests/7/notes",
                        "payload": {"body": "a note"},
                    },
                )

        if closed or lookup_status != 200:
            assert seen.gitlab == []
            assert reply.status_code == 403
            return

        assert reply.status_code == 200
        (sent,) = seen.gitlab
        confirmed_ref = ref if ref.isdecimal() else quote(renamed, safe="")
        assert (sent.method, sent.url.raw_path) == (
            "POST",
            f"/api/v4/projects/{confirmed_ref}/merge_requests/7/notes".encode(),
        )


class TestTheRecord:
    def test_a_landed_write_is_recorded_with_its_link_and_its_run(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        (entry,) = seen.recorded
        assert (entry.status, entry.project, entry.item, entry.kind, entry.url) == (
            "landed",
            PRODUCT,
            "merge_requests/7",
            "note",
            LANDED_URL,
        )
        assert entry.run_id

    def test_a_discussion_links_to_its_first_note(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            answers.body = {"id": "0af3", "notes": [{"id": 77}]}
            ForgeWriterRelay(path).send("POST", NOTE.replace("/notes", "/discussions"), {"body": "x"})

        assert seen.recorded[0].url.endswith("/merge_requests/7#note_77")

    def test_a_write_gitlab_refuses_is_recorded_as_failed_and_still_counts(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1)) as (path, seen, answers):
            answers.statuses = [500]
            response = ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})
            with pytest.raises(ForgeWriterRefusedError):
                ForgeWriterRelay(path).send("POST", NOTE, {"body": "y"})

        assert response.status_code == 500
        failed, refused = seen.recorded
        assert (failed.status, failed.reason) == ("failed", f"{BOT_ACCOUNT}: HTTP 500")
        assert refused.status == "refused"

    def test_a_write_that_never_reached_gitlab_is_recorded_as_failed(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, answers):
            answers.failure = httpx.ConnectError("no route")
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        (entry,) = seen.recorded
        assert (entry.status, entry.reason) == ("failed", f"{BOT_ACCOUNT}: ConnectError")

    def test_a_write_whose_answer_never_came_back_is_recorded_as_unconfirmed_and_still_counts(self) -> None:
        body = {"method": "POST", "endpoint": NOTE, "payload": {"body": "x"}}
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1)) as (path, seen, answers):
            answers.failure = httpx.ReadTimeout("slow")
            first = raw_write(path, body)
            second = raw_write(path, body)

        assert (first.status_code, second.status_code) == (502, 429)
        unconfirmed, refused = seen.recorded
        assert (unconfirmed.status, unconfirmed.reason, refused.status) == (
            "unconfirmed",
            f"{BOT_ACCOUNT}: ReadTimeout",
            "refused",
        )

    def test_a_route_the_writer_does_not_admit_is_refused_and_the_attempt_is_recorded(self) -> None:
        close = {
            "method": "PUT",
            "endpoint": "projects/example-group%2Fexample-product/merge_requests/7",
            "payload": {},
        }
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = raw_write(path, close)

        (entry,) = seen.recorded
        assert response.status_code == 403
        assert (entry.status, entry.kind) == ("refused", "other")
        assert "is not a comment" in entry.reason
        assert seen.gitlab == []

    def test_a_project_without_a_token_is_refused_and_the_attempt_is_recorded(self) -> None:
        elsewhere = "projects/example-group%2Fsomething-else/merge_requests/7/notes"
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = raw_write(path, {"method": "POST", "endpoint": elsewhere, "payload": {"body": "x"}})

        (entry,) = seen.recorded
        assert response.status_code == 403
        assert (entry.status, entry.item) == ("refused", "merge_requests/7")
        assert "no write token" in entry.reason

    def test_a_refused_comment_is_recorded_under_the_projects_canonical_path(self) -> None:
        encoded = "projects/Example%2FProduct/merge_requests/7/notes"
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = raw_write(path, {"method": "POST", "endpoint": encoded, "payload": {"body": "x"}})

        (entry,) = seen.recorded
        assert response.status_code == 403
        assert entry.project == "example/product"

    def test_the_relay_reads_the_writers_record_back_newest_last(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, _seen, _answers):
            relay = ForgeWriterRelay(path)
            relay.send("POST", NOTE, {"body": "1"})
            relay.send("POST", OTHER_NOTE, {"body": "2"})

            only_the_newest = relay.log_latest(1)

        assert [entry["url"] for entry in only_the_newest] == [
            f"https://gitlab.com/{PRODUCT}/-/merge_requests/8#note_5150"
        ]

    def test_the_log_refuses_a_limit_that_is_not_a_number(self) -> None:
        with (
            writer_on_socket(tokens=_store()) as (path, _seen, _answers),
            httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client,
        ):
            answer = client.get("/v1/log", params={"limit": "all"})

        assert answer.status_code == 400


def _posted(path: str, route: str, body: object) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client:
        return client.post(route, content=json.dumps(body), headers={"content-type": "application/json"})


class TestNothingLeavesTheWriterWhileTheDeclaredRepositoriesCannotBeRead:
    def test_a_mounted_store_permits_a_declared_write_only_while_it_can_be_read(
        self, control_store: ControlStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control_store.set_setting(
            repos_row.REPOS_SETTING, row_of(entry("product", PRODUCT, actions=list(RULED_ACTIONS)))
        )
        monkeypatch.setenv(ROLE_SETTING, Role.FORGE_WRITER)
        monkeypatch.setenv(MOUNT_DIR_SETTING, str(tmp_path))
        monkeypatch.delenv(URL_SETTING)
        monkeypatch.setattr(repos_row._STATE, "cached", None)
        monkeypatch.setattr(repos_row._STATE, "pinned", None)
        mount = tmp_path / MOUNTED_URL_ID
        mount.write_text(control_store.url, encoding="utf-8")
        payload = {"method": "POST", "endpoint": NOTE, "payload": {"body": "a note"}}

        with writer_on_socket(tokens=_store()) as (path, seen, _):
            assert raw_write(path, payload).status_code == 200
            mount.unlink()
            reply = raw_write(path, payload)

        assert [request.method for request in seen.gitlab] == ["POST"]
        assert reply.status_code == 403
        assert "no forge write goes out" in reply.json()["refused"]

    @pytest.mark.parametrize("bad_file", [False, True])
    def test_a_missing_or_unreadable_mounted_db_url_refuses_before_sending(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, bad_file: bool
    ) -> None:
        monkeypatch.setenv(ROLE_SETTING, Role.FORGE_WRITER)
        monkeypatch.setenv(MOUNT_DIR_SETTING, str(tmp_path))
        monkeypatch.delenv(URL_SETTING, raising=False)
        monkeypatch.setattr(repos_row._STATE, "cached", None)
        monkeypatch.setattr(repos_row._STATE, "pinned", None)
        if bad_file:
            (tmp_path / MOUNTED_URL_ID).write_bytes(b"\xff")

        with writer_on_socket(tokens=_store()) as (path, seen, _):
            reply = raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": {"body": "a note"}})

        assert seen.gitlab == []
        assert reply.status_code == 403
        assert "no forge write goes out" in reply.json()["refused"]

    def test_every_entry_refuses_records_the_refusal_and_sends_nothing(self) -> None:
        routes = ("/v1/write", "/v1/upload", "/v1/approve", "/v1/merge-record")
        with declaring(readable=False), writer_on_socket(tokens=_store()) as (path, seen, _answers):
            answers = [_posted(path, route, {"method": "POST", "endpoint": NOTE}) for route in routes]

        assert [answer.status_code for answer in answers] == [403] * len(routes)
        assert all("no forge write goes out" in answer.json()["refused"] for answer in answers)
        assert seen.gitlab == []
        assert [entry.status for entry in seen.recorded] == ["refused"] * len(routes)


class TestAPayloadThatIsNotAnObject:
    def test_it_is_refused_as_malformed_and_nothing_is_sent_or_recorded(self) -> None:
        with writer_on_socket(tokens=_store()) as (path, seen, _answers):
            response = raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": ["/close"]})

        assert response.status_code == 400
        assert seen.gitlab == []
        assert seen.recorded == []


@override_settings(ROOT_URLCONF=ROOT_URLCONF, MIDDLEWARE=MIDDLEWARE)
class TestTheGuardTheWriterBuildsForItself(SimpleTestCase):
    def setUp(self) -> None:
        views.write_guard.cache_clear()
        self.addCleanup(views.write_guard.cache_clear)
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _post(self) -> object:
        body = {"method": "POST", "endpoint": NOTE, "payload": {"body": "/close"}}
        answer = httpx.Response(201, json={"id": 5150}, request=httpx.Request("POST", "https://gitlab.com"))
        tokens = _store()
        tokens.load()
        with (
            fake_slack() as slack,
            patch("teatree.forge_writer.views.bot_tokens", return_value=tokens),
            patch("teatree.forge_writer.transport.pooled_http.request", return_value=answer) as sent,
        ):
            response = Client().post("/v1/write", data=json.dumps(body), content_type="application/json")
        self.sent = sent
        self.slack = slack
        return response

    @pytest.mark.usefixtures("write_log_channel")
    def test_its_record_lives_in_the_state_directory_the_environment_names(self) -> None:
        env = {"FACTORY_FORGE_WRITER_STATE_DIR": str(self.state), "FACTORY_FORGE_WRITER_CAP_PER_DAY": "7"}
        with patch.dict("os.environ", env):
            response = self._post()

        assert response.status_code == 200
        assert (self.state / "ledger.db").is_file()
        assert self.sent.call_args.kwargs["json"] == {"body": "\\/close"}
        (landed,) = Ledger(self.state / "ledger.db").latest(10)
        short = PRODUCT.rsplit("/", 1)[-1]
        assert self.slack.texts == [f"note {short} · <{LANDED_URL}|{short}!7> · run {landed.run_id} · {BOT_ACCOUNT}"]

    def test_limits_that_cannot_be_read_refuse_every_write_and_send_nothing(self) -> None:
        env = {"FACTORY_FORGE_WRITER_STATE_DIR": str(self.state), "FACTORY_FORGE_WRITER_CAP_PER_DAY": "lots"}
        with patch.dict("os.environ", env):
            response = self._post()

        assert response.status_code == 503
        assert "FACTORY_FORGE_WRITER_CAP_PER_DAY" in response.json()["refused"]
        self.sent.assert_not_called()

    def test_a_record_that_cannot_be_opened_refuses_every_write_and_sends_nothing(self) -> None:
        unwritable = self.state / "a-file"
        unwritable.write_text("", encoding="utf-8")
        with patch.dict("os.environ", {"FACTORY_FORGE_WRITER_STATE_DIR": str(unwritable / "inside")}):
            response = self._post()

        assert response.status_code == 503
        self.sent.assert_not_called()


def test_direct_writes_check_the_destination() -> None:
    closed = entry("product", PRODUCT, closed=True, actions=list(RULED_ACTIONS))
    with declaring([closed]), writer_on_socket(tokens=_store()) as (path, seen, _):
        reply = raw_write(path, {"method": "POST", "endpoint": NOTE, "payload": {"body": "a note"}})
    assert reply.status_code == 403
    assert "closed" in reply.json()["refused"]
    assert seen.gitlab == []
