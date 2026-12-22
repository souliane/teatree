from collections.abc import Iterator
from contextlib import contextmanager
from html import unescape
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from django.test import TestCase, override_settings
from django.urls import reverse

from teatree.backends.slack.scopes import PERSONAL_USER_SCOPES
from teatree.cli.slack.manifest import _USER_SCOPES
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.outlook import outlook
from teatree.secret_store import secret_registry
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError
from teatree.utils.secrets import SecretNotFoundError

TOKEN = "xoxp-connect-canary-1"
CLIENT_SECRET = "client-secret-canary"
APP = {
    secret_registry.SLACK_CONNECT_CLIENT_ID.label: "111.222",
    secret_registry.SLACK_CONNECT_CLIENT_SECRET.label: CLIENT_SECRET,
}
START = "/dash/me/secrets/connect/slack/"
CALLBACK = "/dash/me/secrets/connect/slack/callback/"
SRC = Path(__file__).resolve().parents[2] / "src"


@contextmanager
def _app(values: dict[str, str] = APP) -> Iterator[None]:
    def read(name: str) -> str:
        if name not in values:
            raise SecretNotFoundError(name)
        return values[name]

    with patch("teatree.user_secrets.connect.read_pass_required", side_effect=read):
        yield


@contextmanager
def _slack(*, exchange: dict[str, object], whoami: dict[str, object]) -> Iterator[list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = exchange if request.url.path.endswith("/oauth.v2.access") else whoami
        return httpx.Response(200, json=body)

    def client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(answer))

    with patch("teatree.user_secrets.token_check.http_client", side_effect=client):
        yield seen


@contextmanager
def _writer(**kwargs: object) -> Iterator[MagicMock]:
    with patch.object(SecretWriterClient, "put", **({"return_value": PutResult("ignored", "1")} | kwargs)) as put:
        yield put


GRANTED = {"ok": True, "authed_user": {"id": "U0AMY", "access_token": TOKEN, "token_type": "user"}}
AMY = {"ok": True, "user": "amy", "team": "Example", "user_id": "U0AMY"}


class ConnectTestCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="amy", slack_id="U0AMY")
        Operator.objects.create(gitlab_handle="bob", slack_id="U0BOB")
        invite("amy")
        invite("bob")
        self.amy = Operator.objects.get(gitlab_handle="amy")
        self.bob = Operator.objects.get(gitlab_handle="bob")
        self.client.force_login(self.amy.user)

    def start(self) -> dict[str, list[str]]:
        with _app():
            response = self.client.post(START)
        assert response.status_code == 302
        sent = urlsplit(response.url)
        assert f"{sent.scheme}://{sent.netloc}{sent.path}" == "https://slack.com/oauth/v2/authorize"
        return parse_qs(sent.query)

    def come_back(self, **params: str) -> str:
        with _app():
            response = self.client.get(CALLBACK, params, follow=True)
        return unescape(response.content.decode())


class TestConnectingSlack(ConnectTestCase):
    def test_the_button_sends_the_person_to_slack_with_the_apps_id_the_personal_scopes_and_the_callback(self) -> None:
        sent = self.start()

        assert sent["client_id"] == ["111.222"]
        assert sent["user_scope"] == [",".join(PERSONAL_USER_SCOPES)]
        assert "scope" not in sent
        assert sent["redirect_uri"] == [f"http://testserver{CALLBACK}"]
        assert CLIENT_SECRET not in str(sent)

    @override_settings(
        ALLOWED_HOSTS=["factory.example.com"], SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")
    )
    def test_behind_the_tls_proxy_the_callback_slack_returns_to_is_https_on_the_public_host(self) -> None:
        with _app():
            proxied = self.client.post(START, headers={"X-Forwarded-Proto": "https", "Host": "factory.example.com"})
            direct = self.client.post(START, headers={"Host": "factory.example.com"})

        assert parse_qs(urlsplit(proxied.url).query)["redirect_uri"] == [f"https://factory.example.com{CALLBACK}"]
        assert parse_qs(urlsplit(direct.url).query)["redirect_uri"] == [f"http://factory.example.com{CALLBACK}"]

    def test_allowing_on_slack_stores_the_persons_own_token_under_their_handle(self) -> None:
        state = self.start()["state"][0]
        with _slack(exchange=GRANTED, whoami=AMY) as seen, _writer() as put:
            page = self.come_back(code="one-time", state=state)

        assert "Connected Slack as amy on Example" in page
        assert put.call_args.args == ("slack", "amy", None, TOKEN)
        assert UserSecret.objects.get().container_id == "factory-user-slack-amy"
        exchange = parse_qs(seen[0].content.decode())
        assert exchange == {
            "client_id": ["111.222"],
            "client_secret": [CLIENT_SECRET],
            "code": ["one-time"],
            "redirect_uri": [f"http://testserver{CALLBACK}"],
        }
        assert seen[1].url.path.endswith("/auth.test")
        assert seen[1].headers["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in page
        assert CLIENT_SECRET not in page

    def test_the_callback_accepts_only_the_state_it_issued_and_only_once(self) -> None:
        state = self.start()["state"][0]
        with _slack(exchange=GRANTED, whoami=AMY) as seen, _writer() as put:
            forged = self.come_back(code="one-time", state="not-the-one")
            replayed_after_refusal = self.come_back(code="one-time", state=state)

        assert "start again" in forged
        assert "start again" in replayed_after_refusal
        assert seen == []
        assert put.call_count == 0

    def test_a_state_issued_to_another_person_is_refused(self) -> None:
        state = self.start()["state"][0]
        session = self.client.session
        pending = session["user_secret_connect"]
        self.client.force_login(self.bob.user)
        session = self.client.session
        session["user_secret_connect"] = pending
        session.save()

        with _slack(exchange=GRANTED, whoami=AMY) as seen, _writer() as put:
            page = self.come_back(code="one-time", state=state)

        assert "start again" in page
        assert seen == []
        assert put.call_count == 0

    def test_declining_on_slack_says_so_and_stores_nothing(self) -> None:
        state = self.start()["state"][0]
        with _slack(exchange=GRANTED, whoami=AMY) as seen, _writer() as put:
            page = self.come_back(error="access_denied", state=state)

        assert "Slack did not connect: access_denied" in page
        assert seen == []
        assert put.call_count == 0

    def test_a_refused_exchange_is_shown_and_stores_nothing(self) -> None:
        state = self.start()["state"][0]
        with _slack(exchange={"ok": False, "error": "invalid_code"}, whoami=AMY), _writer() as put:
            page = self.come_back(code="old", state=state)

        assert "Slack did not connect: invalid_code" in page
        assert put.call_count == 0

    def test_a_writer_refusal_is_shown_without_the_token(self) -> None:
        state = self.start()["state"][0]
        with (
            _slack(exchange=GRANTED, whoami=AMY),
            _writer(side_effect=SecretWriterError("the secret writer is unavailable", status=503)),
        ):
            page = self.come_back(code="one-time", state=state)

        assert "The secret writer is unavailable" in page
        assert TOKEN not in page
        assert not UserSecret.objects.exists()

    def test_slack_out_of_reach_is_shown_and_stores_nothing(self) -> None:
        state = self.start()["state"][0]

        def unreachable(request: httpx.Request) -> httpx.Response:
            reason = "down"
            raise httpx.ConnectError(reason, request=request)

        client = httpx.Client(transport=httpx.MockTransport(unreachable))
        with patch("teatree.user_secrets.token_check.http_client", return_value=client), _writer() as put:
            page = self.come_back(code="one-time", state=state)

        assert "Slack did not connect: could not ask Slack (ConnectError)" in page
        assert put.call_count == 0

    def test_a_missing_client_secret_is_shown_at_the_callback_and_slack_is_not_asked(self) -> None:
        state = self.start()["state"][0]
        only_the_id = {secret_registry.SLACK_CONNECT_CLIENT_ID.label: "111.222"}
        with _app(only_the_id), _slack(exchange=GRANTED, whoami=AMY) as seen, _writer() as put:
            page = unescape(
                self.client.get(CALLBACK, {"code": "one-time", "state": state}, follow=True).content.decode()
            )

        assert "Connect Slack is not set up on this factory yet" in page
        assert seen == []
        assert put.call_count == 0

    def test_with_no_app_credentials_the_button_says_to_paste_a_token_instead(self) -> None:
        with _app({}):
            response = self.client.post(START, follow=True)

        assert "Connect Slack is not set up on this factory yet" in unescape(response.content.decode())

    def test_the_page_shows_a_connect_button_for_slack(self) -> None:
        page = self.client.get("/dash/me/secrets/").content.decode()

        assert f'action="{reverse("user-secret-connect", args=["slack"])}"' in page
        assert "Connect Slack" in page

    def test_an_unknown_kind_has_no_connect(self) -> None:
        with _app():
            assert self.client.post("/dash/me/secrets/connect/gitlab/").status_code == 404


class TestOneHome:
    def test_the_personal_scopes_are_reads_the_shared_app_already_declares(self) -> None:
        assert set(PERSONAL_USER_SCOPES) <= set(_USER_SCOPES)
        assert not {scope for scope in PERSONAL_USER_SCOPES if scope.endswith(":write")}

    def test_the_authorize_and_exchange_endpoints_are_spelled_in_one_module(self) -> None:
        for spelled, home in (
            ("oauth/v2/authorize", "connect.py"),
            ("oauth.v2.access", "connect.py"),
            ("oauth2/v2.0/authorize", "outlook.py"),
            ("oauth2/v2.0/token", "outlook.py"),
        ):
            homes = sorted(path.name for path in SRC.rglob("*.py") if spelled in path.read_text(encoding="utf-8"))
            assert homes == [home], spelled


MS_START = "/dash/me/secrets/connect/microsoft/"
MS_CALLBACK = "/dash/me/secrets/connect/microsoft/callback/"
MS_REGISTRATION = outlook.OutlookCredentials("tenant-1", "client-1", "ms-client-secret-canary")
MS_REFRESH_TOKEN = "refresh-connect-canary-1"


@contextmanager
def _microsoft(*, redeem_status: int = 200, registration: bool = True) -> Iterator[list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "login.microsoftonline.com":
            body = {"access_token": "bearer-1", "refresh_token": MS_REFRESH_TOKEN}
            return httpx.Response(redeem_status, json=body if redeem_status == 200 else {"error": "invalid_grant"})
        return httpx.Response(200, json={"userPrincipalName": "amy@shop.invalid"})

    def client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(answer))

    registered = (
        patch.object(outlook, "load_credentials", return_value=MS_REGISTRATION)
        if registration
        else patch.object(outlook, "load_credentials", side_effect=outlook.OutlookCredentialsError("none"))
    )
    with registered, patch.object(outlook, "http_client", side_effect=client):
        yield seen


class TestConnectingMicrosoft(ConnectTestCase):
    def start_microsoft(self) -> dict[str, list[str]]:
        with _microsoft():
            response = self.client.post(MS_START)
        assert response.status_code == 302
        sent = urlsplit(response.url)
        assert (
            f"{sent.scheme}://{sent.netloc}{sent.path}"
            == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/authorize"
        )
        return parse_qs(sent.query)

    def test_the_button_sends_the_person_to_microsoft_for_the_delegated_read_of_their_own_mailbox(self) -> None:
        sent = self.start_microsoft()

        assert sent["client_id"] == ["client-1"]
        assert sent["response_type"] == ["code"]
        assert sent["scope"] == [" ".join(outlook.DELEGATED_SCOPES)]
        assert sent["redirect_uri"] == [f"http://testserver{MS_CALLBACK}"]
        assert MS_REGISTRATION.client_secret not in str(sent)

    def test_accepting_stores_the_persons_own_refresh_token_under_their_handle_and_names_their_mailbox(self) -> None:
        state = self.start_microsoft()["state"][0]
        with _microsoft() as seen, _writer() as put:
            page = unescape(
                self.client.get(MS_CALLBACK, {"code": "one-time", "state": state}, follow=True).content.decode()
            )

        assert "Connected Microsoft as amy@shop.invalid" in page
        assert put.call_args.args == ("microsoft", "amy", None, MS_REFRESH_TOKEN)
        assert UserSecret.objects.get().container_id == "factory-user-microsoft-amy"
        redeemed = parse_qs(seen[0].content.decode())
        assert redeemed["grant_type"] == ["authorization_code"]
        assert redeemed["code"] == ["one-time"]
        assert redeemed["client_secret"] == [MS_REGISTRATION.client_secret]
        assert MS_REFRESH_TOKEN not in page
        assert MS_REGISTRATION.client_secret not in page

    def test_microsoft_refusing_the_code_is_shown_and_stores_nothing(self) -> None:
        state = self.start_microsoft()["state"][0]
        with _microsoft(redeem_status=400), _writer() as put:
            page = unescape(self.client.get(MS_CALLBACK, {"code": "old", "state": state}, follow=True).content.decode())

        assert "Microsoft did not connect" in page
        assert put.call_count == 0

    def test_without_the_application_registration_the_button_says_it_is_not_set_up_and_asks_microsoft_nothing(
        self,
    ) -> None:
        with _microsoft(registration=False) as seen:
            page = unescape(self.client.post(MS_START, follow=True).content.decode())

        assert "Connect Microsoft is not set up on this factory yet" in page
        assert seen == []

    def test_the_page_shows_a_connect_button_for_microsoft(self) -> None:
        page = self.client.get("/dash/me/secrets/").content.decode()

        assert f'action="{reverse("user-secret-connect", args=["microsoft"])}"' in page
        assert "Connect Microsoft" in page
