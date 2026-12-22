import json
import re
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from django.test import RequestFactory

from teatree.forge_writer import views
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.guard import LedgerGuard
from teatree.forge_writer.ledger import Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.policy import admit, user_payload
from teatree.forge_writer.secret_names import USER_FALLBACK_NAME_SETTING
from teatree.forge_writer.slack_log import line_of
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.forge_writer.user_fallback import UserFallbackStore
from teatree.seam_default import overlay_settings
from tests._declared_repos import declare, entry

PROJECT = "example/product"
TOKEN = "writer-user-canary-e374"
BLANK = "   "
ENDPOINT = "projects/example%2Fproduct/merge_requests"


@pytest.fixture(autouse=True)
def _the_project_is_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("product", PROJECT)])


def secret(**changes: object) -> str:
    return json.dumps(
        {
            "handle": "operator",
            "token": TOKEN,
            "projects": [PROJECT],
            "until": "2098-01-01",
            "ref": "test authorization",
        }
        | changes
    )


def read(url: str, **_kwargs: object) -> httpx.Response:
    data: object = {"id": 40, "default_branch": "main", "path_with_namespace": PROJECT}
    if "personal_access_tokens" in url:
        data = {"scopes": ["api"], "user_id": 71, "expires_at": "2099-01-01"}
    elif url.endswith("/user"):
        data = {"id": 71, "username": "operator"}
    elif url.endswith("merge_requests/7"):
        data = {"author": {"id": 71}}
    return httpx.Response(200, json=data, request=httpx.Request("GET", url))


def test_user_mr_create_and_edit_use_the_writer_secret_and_keep_the_audit(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def send(method: str, url: str, **kwargs: object) -> httpx.Response:
        request = httpx.Request(method, url, headers=kwargs["headers"], json=kwargs["json"])
        seen.append(request)
        return httpx.Response(
            201, json={"iid": 7, "web_url": "https://gitlab.com/example/product/-/merge_requests/7"}, request=request
        )

    store = UserFallbackStore(fetch=secret)
    ledger = Ledger(tmp_path / "writer.db")
    guard = LedgerGuard(ledger, WriteLimits(20, 300), "https://gitlab.com")
    with (
        patch.object(views, "user_tokens", return_value=store),
        patch.object(views, "write_guard", return_value=guard),
        patch("teatree.forge_client.pool.api.get", side_effect=read),
        patch("teatree.forge_client.pool.api.request", side_effect=send),
    ):
        for method, endpoint, payload in (
            ("POST", ENDPOINT, {"source_branch": "feature", "title": "title", "description": "line one\nline two"}),
            ("PUT", ENDPOINT + "/7", {"description": "updated"}),
        ):
            response = views.write(
                RequestFactory().post(
                    "/v1/write",
                    data=json.dumps({"method": method, "endpoint": endpoint, "payload": payload, "run": "test"}),
                    content_type="application/json",
                )
            )
            assert response.status_code == 200, response.content
    assert [request.headers["private-token"] for request in seen] == [TOKEN, TOKEN]
    assert json.loads(seen[0].content)["target_branch"] == "main"
    assert len(ledger.latest(10)) == 2
    assert all(entry.status == "landed" for entry in ledger.latest(10))
    assert [entry.url for entry in ledger.latest(10)] == ["https://gitlab.com/example/product/-/merge_requests/7"] * 2
    assert "user_fallback" in ledger.latest(10)[0].reason
    assert re.search(r"\(user_fallback fp:[0-9a-f]{8}, until", ledger.latest(10)[0].reason)
    assert TOKEN not in json.dumps(store.health()) + repr(ledger.latest(10))
    assert "as operator (user_fallback" in line_of(ledger.latest(10)[0])


def test_writer_health_reports_the_user_fallback_without_its_token(tmp_path: Path) -> None:
    store = UserFallbackStore(fetch=secret)
    guard = LedgerGuard(Ledger(tmp_path / "writer.db"), WriteLimits(20, 300), "https://gitlab.com")
    with (
        patch.object(views, "user_tokens", return_value=store),
        patch.object(views, "write_guard", return_value=guard),
        patch.object(views, "bot_tokens", return_value=Mock(health=dict)),
        patch("teatree.forge_client.pool.api.get", side_effect=read),
    ):
        store.token_for(PROJECT)
        response = views.health(RequestFactory().get("/v1/health"))

    report = json.loads(response.content)["user_fallback"]
    assert (report["handle"], report["projects"], report["fingerprint"]) == ("operator", [PROJECT], fingerprint(TOKEN))
    assert TOKEN not in response.content.decode()


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("offline"), None])
def test_failed_user_writes_keep_the_selected_account_in_the_audit(tmp_path: Path, failure: Exception | None) -> None:
    store = UserFallbackStore(fetch=secret)
    ledger = Ledger(tmp_path / "writer.db")
    guard = LedgerGuard(ledger, WriteLimits(20, 300), "https://gitlab.com")
    with (
        patch.object(views, "user_tokens", return_value=store),
        patch.object(views, "write_guard", return_value=guard),
        patch("teatree.forge_client.pool.api.get", side_effect=read),
        patch("teatree.forge_client.pool.api.request", side_effect=failure, return_value=httpx.Response(403, json={})),
    ):
        response = views.write(
            RequestFactory().post(
                "/v1/write",
                data=json.dumps(
                    {"method": "POST", "endpoint": ENDPOINT, "payload": {"source_branch": "feature", "title": "title"}}
                ),
                content_type="application/json",
            )
        )
    assert response.status_code == (502 if failure else 200)
    entry = ledger.latest(10)[0]
    assert entry.status == ("unconfirmed" if failure else "failed")
    assert "as operator (user_fallback" in entry.reason
    assert TOKEN not in line_of(entry)


@pytest.mark.parametrize(
    "changes",
    [
        {"until": "2000-01-01"},
        {"projects": ["example/other"]},
        {"projects": [PROJECT, None]},
        {"projects": [PROJECT, "example-group/tooling/example-factory"]},
        {"handle": "wrong"},
    ],
)
def test_invalid_or_expired_writer_authorization_never_reaches_a_write(changes: dict[str, object]) -> None:
    store = UserFallbackStore(fetch=lambda: secret(**changes))
    with (
        patch("teatree.forge_client.pool.api.get", side_effect=read),
        pytest.raises(NoWriteTokenError),
    ):
        store.prepare(admit("POST", ENDPOINT, allow_user=True), "POST", {"source_branch": "feature", "title": "title"})


@pytest.mark.parametrize(
    "payload",
    [{"state_event": "close"}, {"labels": "admin"}, {"description": "ok", "merge_when_pipeline_succeeds": True}],
)
def test_mr_user_lane_refuses_non_allowlisted_fields(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="accepts only"):
        user_payload(admit("PUT", ENDPOINT + "/7", allow_user=True), payload)


@pytest.mark.parametrize("change", [{"scopes": ["write_repository"]}, {"expires_at": "2000-01-01"}, {"revoked": True}])
def test_writer_rejects_insufficient_expired_and_revoked_api_tokens(change: dict[str, object]) -> None:
    def answer(url: str, **kwargs: object) -> httpx.Response:
        response = read(url, **kwargs)
        if "personal_access_tokens" in url:
            return httpx.Response(200, json=response.json() | change, request=response.request)
        return response

    with patch("teatree.forge_client.pool.api.get", side_effect=answer), pytest.raises(NoWriteTokenError):
        UserFallbackStore(fetch=secret).prepare(
            admit("POST", ENDPOINT, allow_user=True), "POST", {"source_branch": "feature", "title": "title"}
        )


def test_an_edit_carries_the_squash_flag() -> None:
    edit = {"description": "the whole change", "squash": False}

    with patch("teatree.forge_client.pool.api.get", side_effect=read):
        prepared = UserFallbackStore(fetch=secret).prepare(admit("PUT", ENDPOINT + "/7", allow_user=True), "PUT", edit)

    assert prepared == edit


@pytest.mark.parametrize(
    ("method", "endpoint", "payload"),
    [
        ("PUT", ENDPOINT + "/7", {"squash": "false"}),
        ("PUT", ENDPOINT + "/7", {"add_labels": "needs-triage"}),
        ("PUT", ENDPOINT + "/7", {"description": True}),
        ("POST", ENDPOINT, {"source_branch": "feature", "title": "title", "squash": True}),
        ("POST", ENDPOINT, {"source_branch": "feature", "title": "title", "add_labels": "needs-triage"}),
    ],
)
def test_mr_user_lane_refuses_a_field_of_the_wrong_type_or_outside_its_write(
    method: str, endpoint: str, payload: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="accepts only"):
        user_payload(admit(method, endpoint, allow_user=True), payload)


RULED = "example-group/example-product"


def _product_merge_request(state: str) -> object:
    def answer(url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("merge_requests/7"):
            body = {"author": {"id": 71}, "state": state}
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))
        return read(url, **kwargs)

    return answer


def test_writer_edits_the_description_of_an_open_product_merge_request() -> None:
    endpoint = f"projects/{RULED.replace('/', '%2F')}/merge_requests/7"
    with patch("teatree.forge_client.pool.api.get", side_effect=_product_merge_request("opened")):
        prepared = UserFallbackStore(fetch=lambda: secret(projects=[RULED])).prepare(
            admit("PUT", endpoint, allow_user=True), "PUT", {"description": "the whole change"}
        )
    assert prepared == {"description": "the whole change"}


@pytest.mark.parametrize("state", ["closed", "merged", "locked"])
def test_writer_refuses_an_edit_of_a_product_merge_request_that_is_not_open(state: str) -> None:
    endpoint = f"projects/{RULED.replace('/', '%2F')}/merge_requests/7"
    with (
        patch("teatree.forge_client.pool.api.get", side_effect=_product_merge_request(state)),
        pytest.raises(NoWriteTokenError, match=state),
    ):
        UserFallbackStore(fetch=lambda: secret(projects=[RULED])).prepare(
            admit("PUT", endpoint, allow_user=True), "PUT", {"description": "the whole change"}
        )


def test_writer_refuses_an_edit_of_another_users_mr() -> None:
    def answer(url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("merge_requests/7"):
            return httpx.Response(200, json={"author": {"id": 99}}, request=httpx.Request("GET", url))
        return read(url, **kwargs)

    with (
        patch("teatree.forge_client.pool.api.get", side_effect=answer),
        pytest.raises(NoWriteTokenError, match="another account"),
    ):
        UserFallbackStore(fetch=secret).prepare(admit("PUT", ENDPOINT + "/7", allow_user=True), "PUT", {"title": "new"})


def test_user_introspection_is_pinned_and_an_authorization_expires_inside_the_cache() -> None:
    with (
        patch.object(overlay_settings, "GITLAB_URL", "https://evil.example/api/v4"),
        patch("teatree.forge_client.pool.api.get", side_effect=read) as requests,
    ):
        store = UserFallbackStore(fetch=secret)
        assert store.token_for(PROJECT) == TOKEN
        assert store.path_for("40") == PROJECT
        assert all(call.args[0].startswith("https://gitlab.com/api/v4/") for call in requests.call_args_list)
        with patch("teatree.forge_writer.user_fallback.datetime") as clock:
            clock.now.return_value.date.return_value = date(2098, 1, 1)
            with pytest.raises(NoWriteTokenError, match="expired"):
                store.token_for(PROJECT)
            assert "expired" in store.health()["problem"]


@pytest.mark.parametrize(
    "raw",
    [
        "null",
        "[]",
        secret(handle=""),
        secret(token=""),
        secret(token=BLANK),
        secret(token=TOKEN + "\nvalue"),
        secret(token=TOKEN + "\0value"),
    ],
)
def test_malformed_user_secrets_fail_closed_without_echoing_values(raw: str) -> None:
    with patch("teatree.forge_client.pool.api.get", side_effect=read), pytest.raises(NoWriteTokenError):
        UserFallbackStore(fetch=lambda: raw).token_for(PROJECT)


@pytest.mark.parametrize("project", [[], {"id": "not-an-id"}, {"id": 40, "default_branch": None}])
def test_unreadable_project_identity_or_default_branch_refuses_the_create(project: object) -> None:
    def answer(url: str, **kwargs: object) -> httpx.Response:
        if "/projects/" in url:
            return httpx.Response(200, json=project, request=httpx.Request("GET", url))
        return read(url, **kwargs)

    with patch("teatree.forge_client.pool.api.get", side_effect=answer), pytest.raises(NoWriteTokenError):
        UserFallbackStore(fetch=secret).prepare(
            admit("POST", ENDPOINT, allow_user=True), "POST", {"title": "title", "source_branch": "feature"}
        )


def test_the_default_store_reads_only_its_named_writer_secret_and_refresh_discards_revoked_authorization() -> None:
    now = [0.0]
    with (
        patch.dict("os.environ", {USER_FALLBACK_NAME_SETTING: "fixture-user-secret"}),
        patch("teatree.forge_writer.user_fallback.fetch_secret", return_value=secret()) as fetch,
        patch("teatree.forge_client.pool.api.get", side_effect=read),
    ):
        store = UserFallbackStore(clock=lambda: now[0])
        assert store.token_for(PROJECT) == TOKEN
        fetch.assert_called_once_with("fixture-user-secret")
        fetch.return_value = "null"
        store.refresh_soon()
        with pytest.raises(NoWriteTokenError):
            store.token_for(PROJECT)
        assert store.health()["projects"] == []


def test_the_user_lane_accepts_an_explicit_target_and_rejects_empty_or_wrong_fields() -> None:
    store = UserFallbackStore(fetch=secret)
    admitted = admit("POST", ENDPOINT, allow_user=True)
    with patch("teatree.forge_client.pool.api.get", side_effect=read):
        assert (
            store.prepare(admitted, "POST", {"source_branch": "feature", "target_branch": "release", "title": "title"})[
                "target_branch"
            ]
            == "release"
        )
        with pytest.raises(NoWriteTokenError, match="could not be verified"):
            store.prepare(admitted, "POST", {})


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_token_gitlab_refuses_is_named_invalid_not_unavailable(status: int) -> None:
    def refused(url: str, **kwargs: object) -> httpx.Response:
        if "personal_access_tokens" in url:
            return httpx.Response(status, request=httpx.Request("GET", url))
        return read(url, **kwargs)

    store = UserFallbackStore(fetch=secret)
    with patch("teatree.forge_client.pool.api.get", side_effect=refused), pytest.raises(NoWriteTokenError):
        store.grant()

    assert (store.error_class, store.health()["error_class"]) == ("invalid", "invalid")


def test_a_gitlab_the_writer_cannot_reach_stays_unavailable() -> None:
    store = UserFallbackStore(fetch=secret)
    unreachable = httpx.ConnectError("no route")
    with patch("teatree.forge_client.pool.api.get", side_effect=unreachable), pytest.raises(NoWriteTokenError):
        store.grant()

    assert store.error_class == "unavailable"


def test_a_failed_load_is_retried_at_once_and_a_good_load_keeps_its_window(caplog: pytest.LogCaptureFixture) -> None:
    fetches: list[str] = []

    def fetch() -> str:
        fetches.append("fetch")
        return secret()

    outage = [httpx.ReadTimeout("slow")]

    def gitlab(url: str, **kwargs: object) -> httpx.Response:
        if outage:
            raise outage.pop()
        return read(url, **kwargs)

    store = UserFallbackStore(fetch=fetch, clock=lambda: 100.0)
    with patch("teatree.forge_client.pool.api.get", side_effect=gitlab):
        with pytest.raises(NoWriteTokenError, match=r"unavailable: ReadTimeout during the token read"):
            store.grant()
        assert store.grant().handle == "operator"
        assert store.grant().handle == "operator"

    assert len(fetches) == 2
    assert "ReadTimeout during the token read" in caplog.text
    assert TOKEN not in caplog.text
