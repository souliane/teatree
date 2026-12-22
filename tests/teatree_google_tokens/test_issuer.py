import datetime as dt
import json
from urllib.parse import urlsplit

import pytest
import requests

from teatree.google_tokens.issuer import PROJECTS_SETTING, ImpersonatedTokenSource, TrustedGoogleRequest
from teatree.google_tokens.leases import TokenUnavailableError

TARGET = "factory-worker@example-project.iam.gserviceaccount.com"
FACTORY_PROJECTS = "example-project, example-shared"
type GoogleCalls = list[tuple[str, dict[str, object]]]
#: The lifetime Google grants at most, whatever is asked; a test lowers it to model a shorter grant.
granted_seconds = [3600]


@pytest.fixture(autouse=True)
def factory_projects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROJECTS_SETTING, FACTORY_PROJECTS)


@pytest.fixture
def google_rpc(monkeypatch: pytest.MonkeyPatch) -> GoogleCalls:
    calls: GoogleCalls = []
    granted_seconds[0] = 3600

    def send(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        assert self.trust_env is False
        calls.append((url, kwargs))
        host, path = urlsplit(url).hostname, urlsplit(url).path
        if host == "iamcredentials.googleapis.com":
            assert path.endswith(TARGET + ":generateAccessToken")
            headers = kwargs["headers"]
            assert isinstance(headers, dict)
            assert headers["authorization"] == "Bearer synthetic-source-token"
            asked = kwargs["data"]
            assert isinstance(asked, bytes | str)
            granted = min(int(json.loads(asked)["lifetime"].removesuffix("s")), granted_seconds[0])
            payload = {
                "accessToken": f"synthetic-impersonated-token-{len(calls)}",
                "expireTime": (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=granted)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        elif path.endswith("/token"):
            payload = {"access_token": "synthetic-source-token", "expires_in": 3600, "token_type": "Bearer"}
        elif path.endswith("/universe/universe-domain"):
            payload = "googleapis.com"
        else:
            payload = {
                "email": "source@example-shared.iam.gserviceaccount.com",
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
                "aliases": ["default"],
            }
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode() if not isinstance(payload, str) else payload.encode()
        response.headers["content-type"] = "application/json"
        return response

    monkeypatch.setattr(requests.Session, "request", send)
    return calls


def impersonation_calls(google_rpc: GoogleCalls) -> GoogleCalls:
    return [(url, kwargs) for url, kwargs in google_rpc if urlsplit(url).hostname == "iamcredentials.googleapis.com"]


def test_the_real_google_sdk_mints_and_caches_an_hour_long_impersonated_lease(google_rpc: GoogleCalls) -> None:
    source = ImpersonatedTokenSource(TARGET)

    first, second = source.read(), source.read()

    assert first.access_token.startswith("synthetic-impersonated-token")
    assert first == second
    calls = impersonation_calls(google_rpc)
    assert len(calls) == 1
    body = calls[0][1]["data"]
    assert isinstance(body, bytes | str)
    payload = json.loads(body)
    assert payload["lifetime"] == "3600s"
    assert payload["scope"] == ["https://www.googleapis.com/auth/cloud-platform"]
    assert dt.timedelta(minutes=59) < first.expires_at - dt.datetime.now(dt.UTC) <= dt.timedelta(minutes=60)


def test_a_cached_lease_with_less_than_a_run_left_is_minted_again_so_every_served_lease_outlives_a_run(
    google_rpc: GoogleCalls,
) -> None:
    granted_seconds[0] = 40 * 60
    source = ImpersonatedTokenSource(TARGET)

    first, second = source.read(), source.read()

    assert first.access_token != second.access_token
    assert len(impersonation_calls(google_rpc)) == 2


def requested_scopes(google_rpc: GoogleCalls) -> list[list[str]]:
    bodies = [kwargs["data"] for _, kwargs in impersonation_calls(google_rpc)]
    return [json.loads(body)["scope"] for body in bodies if isinstance(body, bytes | str)]


def test_the_secret_writer_token_keeps_the_cloud_platform_scope(google_rpc: GoogleCalls) -> None:
    ImpersonatedTokenSource(TARGET).read()

    assert requested_scopes(google_rpc) == [["https://www.googleapis.com/auth/cloud-platform"]]


def test_an_impersonated_token_needs_a_named_account() -> None:
    with pytest.raises(ValueError, match="must be a service account"):
        ImpersonatedTokenSource("")


@pytest.mark.parametrize("url", ["http://elsewhere.invalid/computeMetadata/v1/", "https://elsewhere.invalid/token"])
def test_a_credential_request_cannot_leave_the_pinned_google_hosts(google_rpc: GoogleCalls, url: str) -> None:
    with pytest.raises(TokenUnavailableError):
        TrustedGoogleRequest()(url)

    assert google_rpc == []


def test_an_impersonation_refusal_returns_only_a_generic_failure(
    google_rpc: GoogleCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = requests.Session.request

    def request(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        if urlsplit(url).hostname == "iamcredentials.googleapis.com":
            response = requests.Response()
            response.status_code = 403
            response._content = b'{"error": {"message": "synthetic-sensitive-issuer-response"}}'
            return response
        return send(self, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)

    with pytest.raises(TokenUnavailableError, match="unavailable") as caught:
        ImpersonatedTokenSource(TARGET).read()

    assert "synthetic-sensitive" not in str(caught.value)
    assert google_rpc


def test_a_metadata_transport_failure_is_reported_without_retrying_or_echoing_its_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def unavailable(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        del self, method, kwargs
        calls.append(url)
        message = "synthetic-sensitive-transport-message"
        raise requests.Timeout(message)

    monkeypatch.setattr(requests.Session, "request", unavailable)
    with pytest.raises(TokenUnavailableError) as caught:
        TrustedGoogleRequest()(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
        )

    assert len(calls) == 1
    assert "synthetic-sensitive" not in str(caught.value)


@pytest.mark.parametrize(
    "account",
    [
        TARGET,
        "broker@example-shared.iam.gserviceaccount.com",
    ],
)
def test_a_service_account_in_an_existing_factory_project_is_accepted(account: str) -> None:
    ImpersonatedTokenSource(account)


@pytest.mark.parametrize(
    "account",
    [
        "factory-worker@another-project.iam.gserviceaccount.com",
        "factory-worker@example-project.iam.gserviceaccount.com.evil.example",
        "someone@example.com",
        "",
    ],
)
def test_a_target_outside_those_projects_is_refused(account: str) -> None:
    with pytest.raises(ValueError, match="must be a service account"):
        ImpersonatedTokenSource(account)


def test_with_no_project_named_no_service_account_is_impersonated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PROJECTS_SETTING)

    with pytest.raises(ValueError, match=PROJECTS_SETTING):
        ImpersonatedTokenSource(TARGET)
